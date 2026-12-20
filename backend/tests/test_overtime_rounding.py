"""Synthetic overtime allocation and payroll policy regressions."""

# ruff: noqa: F811
import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import payroll_automation
from app.domain.overtime_findings import Candidate, PayslipLine, match_lines
from app.domain.overtime_pay import allocate
from app.persistence.models import AuditEvent, OvertimeEntry, PayrollRun, PayrollRunStatus
from tests.test_overtime_month import RULE, move
from tests.test_overtime_rate import adjust
from tests.test_overtime_weekly import client, rows, scope  # noqa: F401


def row(i, rate=1235, mult=15000, hours="1.00", day=1):
    return OvertimeEntry(
        id=i,
        employment_id=1,
        work_date=date(2026, 6, day),
        hourly_rate_pence=rate,
        multiplier_bps=mult,
        hours=Decimal(hours),
    )


def test_penny_ties_by_work_date_then_id():
    entries = [row(1, day=2), row(2)]
    assert allocate(entries, "per_entry") == {1: 1852, 2: 1852}
    assert allocate(entries, "by_rate") == {1: 1852, 2: 1853}
    assert allocate([row(2), row(1)], "by_rate") == {1: 1853, 2: 1852}


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([row(1)], {1: 1853}),
        ([row(1, 1001, hours="0.50"), row(2, 1001, hours="0.50")], {1: 751, 2: 751}),
        ([row(1, 1001, 15000), row(2, 3003, 5000)], {1: 1502, 2: 1501}),
        ([row(1, 1001, 15000), row(2, 1003, 15000)], {1: 1502, 2: 1505}),
        ([row(1, 1, 14999), row(2, 1, 15001)], {1: 1, 2: 2}),
        ([row(1, 1235, hours="0.10"), row(2, 1235, hours="0.30")], {1: 185, 2: 556}),
    ],
)
def test_exact_effective_rates_and_fractions(entries, expected):
    assert allocate(entries, "by_rate") == expected
    assert allocate(entries[::-1], "by_rate") == expected


def synthetic(client, scope, monkeypatch, method="by_rate"):
    h, _ = scope
    refresh = payroll_automation.refresh
    monkeypatch.setattr(
        payroll_automation, "refresh", lambda s, e: refresh(s, e, today=date(2026, 12, 1))
    )
    created = client.post(
        "/api/v1/employments",
        headers=h,
        json={
            "employer": "Synthetic hourly",
            "profile_id": int(h["X-Profile-Id"]),
            "start_date": "2026-12-01",
            "contracted_hours": "37.5",
            "initial_salary": 2408250,
            "initial_tax_code": "1257L",
            "salary_policy": "equal_monthly",
            "payday_rule": RULE,
            "overtime_multipliers": {"weekday": 15000},
            "overtime_rounding": method,
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["overtime_rounding"] == method
    return h, created.json()["id"]


def add(client, scope, day, approve=True, hours="1"):
    h, eid = scope
    path = f"/api/v1/employments/{eid}/overtime-entries"
    res = client.post(
        path, headers=h, json={"work_date": day, "hours": hours, "multiplier_bps": 15000}
    )
    assert res.status_code == 201, res.text
    i = res.json()["id"]
    if approve:
        for action in ("submit", "approve"):
            res = client.post(f"{path}/{i}/{action}", headers=h)
            assert res.status_code == 200, res.text
    return res.json()


def policy(client, scope, method):
    h, eid = scope
    return client.patch(f"/api/v1/employments/{eid}", headers=h, json={"overtime_rounding": method})


def test_change_rebuilds_existing_and_reverts_preserving_evidence(client, scope, monkeypatch):
    assert (
        client.get(f"/api/v1/employments/{scope[1]}", headers=scope[0]).json()["overtime_rounding"]
        == "per_entry"
    )
    job = synthetic(client, scope, monkeypatch, "per_entry")
    for day in ("2026-12-14", "2026-12-15", "2026-12-16"):
        add(client, job, day)
    original = rows(client, job)
    assert [r["pay_pence"] for r in original] == [1852, 1852, 1852]
    with Session(client.app.state.engine) as s:
        runs = list(
            s.scalars(
                select(PayrollRun)
                .where(PayrollRun.employment_id == job[1])
                .order_by(PayrollRun.pay_date)
            )
        )
        first, second, third = runs[:3]
        second.status = PayrollRunStatus.reconciled
        second.verified_ytd_taxable_pence = 410000
        second.verified_ytd_tax_pence = 24000
        third.components[0].actual_pence = 123
        s.commit()
        before = [
            (r.gross_pence, r.net_pence, r.calculation_inputs, r.forecast_stale) for r in runs
        ]
        assert policy(client, job, "by_rate").status_code == 200
        s.expire_all()
        assert first.gross_pence == before[0][0] + 1
        assert json.loads(first.calculation_inputs)["overtime_rounding"] == "by_rate"
        assert not first.forecast_stale
        assert [
            (r.gross_pence, r.net_pence, r.calculation_inputs, r.forecast_stale) for r in runs[1:3]
        ] == before[1:3]
        assert third.components[0].actual_pence == 123
        assert adjust(client, job, original[:1]).status_code == 409
        assert [r["pay_pence"] for r in rows(client, job)] == [1853, 1852, 1852]
        assert policy(client, job, "per_entry").status_code == 200
        s.expire_all()
        assert (first.gross_pence, first.net_pence) == before[0][:2]
        assert rows(client, job) == original
        assert any(
            "previous_overtime_rounding" in (a.payload or "") for a in s.scalars(select(AuditEvent))
        )


def test_peers_week_and_cutoff_move_preview_undo_and_stale(client, scope, monkeypatch):
    job = synthetic(client, scope, monkeypatch)
    first = add(client, job, "2026-12-07")
    add(client, job, "2026-12-14")
    assert adjust(client, job, [first]).status_code == 409
    before = rows(client, job)
    assert sum(r["pay_pence"] for r in before) == 3705
    assert before[0]["quotes"]["rate"] == {"pay_pence": 2470, "peer_delta_pence": 1}
    assert adjust(client, job, [before[0]]).status_code == 200
    assert [r["pay_pence"] for r in rows(client, job)] == [2470, 1853]
    assert adjust(client, job, rows(client, job)[:1], undo=True).status_code == 200
    current = rows(client, job)
    assert current[0]["quotes"]["month"] == {"pay_pence": 1853, "peer_delta_pence": 1}
    assert move(client, job, current[:1]).status_code == 200
    assert [r["pay_pence"] for r in rows(client, job)] == [1853, 1853]
    assert move(client, job, rows(client, job)[:1], undo=True).status_code == 200
    add(client, job, "2026-12-15")
    add(client, job, "2026-12-16")
    pending = add(client, job, "2026-12-17", False)
    assert pending["pay_pence"] == 1853
    week = {"week_start": "2026-12-14"}
    current = rows(client, job)
    assert [r["pay_pence"] for r in current] == [1853, 1853, 1852, 1853, 1853]
    for action, key in [(move, "week_month"), (adjust, "week_rate")]:
        selected = rows(client, job)[1:]
        expected = [r["quotes"][key]["pay_pence"] for r in selected]
        changed = action(client, job, selected, **week)
        assert changed.status_code == 200, changed.text
        assert [r["pay_pence"] for r in rows(client, job)[1:]] == expected
        assert action(client, job, rows(client, job)[1:], undo=True, **week).status_code == 200
        assert [r["pay_pence"] for r in rows(client, job)] == [r["pay_pence"] for r in current]


def test_setting_is_owner_only_and_validated(client, scope):
    h, eid = scope
    assert policy(client, scope, None).status_code == 422
    assert policy(client, scope, "unknown").status_code == 422
    other = client.post(
        "/api/v1/profiles", headers=h, json={"display_name": "Other", "role": "admin"}
    ).json()
    assert policy(
        client, ({**h, "X-Profile-Id": str(other["id"])}, eid), "by_rate"
    ).status_code in (403, 404)
    household = client.post("/api/v1/households", json={"name": "Second"}).json()
    assert policy(
        client, ({"X-Household-Id": str(household["id"])}, eid), "by_rate"
    ).status_code in (403, 404)


def test_identical_effective_rates_match_one_payslip_line():
    work = date(2026, 1, 1)
    candidates = [
        Candidate(1, work, Decimal(1), 1235, 15000),
        Candidate(2, work, Decimal(1), 3705, 5000),
    ]
    lines = [PayslipLine("overtime", Decimal(2), 1853)]
    found = match_lines(lines, candidates, cutoff_start=work, cutoff_end=work, by_rate=True)
    assert [f.status for f in found] == ["match"]
    short = match_lines(
        [PayslipLine("part", Decimal(1), 1853)],
        candidates,
        cutoff_start=work,
        cutoff_end=work,
        by_rate=True,
    )
    assert short[0].employer_owed_pence == 1852


def test_open_income_and_cumulative_pay_follow_switch(client, scope, monkeypatch):
    from app.persistence.models import Account, ExpectedMovement, ExpectedSource

    job = synthetic(client, scope, monkeypatch, "per_entry")
    h, eid = job
    with Session(client.app.state.engine) as s:
        account = Account(
            household_id=int(h["X-Household-Id"]),
            owner_profile_id=int(h["X-Profile-Id"]),
            name="Synthetic",
            type="personal",
            opening_date=date(2026, 1, 1),
        )
        s.add(account)
        s.commit()
        assert (
            client.patch(
                f"/api/v1/employments/{eid}", headers=h, json={"paid_into_account_id": account.id}
            ).status_code
            == 200
        )
        for day in ("2026-12-14", "2026-12-15"):
            add(client, job, day)
        first, later = list(
            s.scalars(
                select(PayrollRun)
                .where(PayrollRun.employment_id == eid)
                .order_by(PayrollRun.pay_date)
            )
        )[:2]

        def figures():
            s.expire_all()
            for run in (first, later):
                assert not run.forecast_stale
                assert run.net_pence == s.scalar(
                    select(ExpectedMovement.amount_pence).where(
                        ExpectedMovement.source_type == ExpectedSource.payroll_run,
                        ExpectedMovement.source_id == run.id,
                    )
                )
            return (
                first.gross_pence,
                first.net_pence,
                json.loads(later.calculation_inputs)["ytd_taxable_pence"],
                later.net_pence,
            )

        old = figures()
        assert policy(client, job, "by_rate").status_code == 200
        revised = figures()
        assert revised[0] == old[0] + 1 and revised[2] == old[2] + 1
        assert policy(client, job, "by_rate").status_code == 200
        assert figures() == revised
        assert policy(client, job, "per_entry").status_code == 200
        assert figures() == old


def test_week_approval_simulates_group_including_submitted_peers(client, scope, monkeypatch):
    job = synthetic(client, scope, monkeypatch)
    for day in ("2026-12-07", "2026-12-08"):
        entry = add(client, job, day, approve=False)
        path = f"/api/v1/employments/{job[1]}/overtime-entries/{entry['id']}/submit"
        assert client.post(path, headers=job[0]).status_code == 200
    submitted = rows(client, job)
    assert [r["quotes"]["week_approve"]["pay_pence"] for r in submitted] == [1853, 1852]
    assert {r["pay_month"] for r in submitted} == {"2026-12-01"}


def test_concurrent_edits_to_different_peers_require_new_preview(client, scope, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    job = synthetic(client, scope, monkeypatch)
    add(client, job, "2026-12-07")
    add(client, job, "2026-12-14")
    gate = Barrier(2)

    def request(entry):
        gate.wait(timeout=10)
        return adjust(client, job, [entry]).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(request, rows(client, job))) == [200, 409]
    assert sorted(r["pay_pence"] for r in rows(client, job)) == [1853, 2470]
