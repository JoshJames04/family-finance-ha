# ruff: noqa: F811
"""Synthetic rate, concurrency and payroll integration checks."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import select

from app.domain import overtime as ot
from app.domain import overtime_month as om
from app.domain import payroll_automation
from app.domain.payroll import PayrollError
from app.persistence.models import (
    ExpectedMovement,
    ExpectedSource,
    PayrollRun,
    PayrollRunStatus,
    PensionMode,
    StudentLoanPlan,
)
from tests.test_overtime_month import RULE, configure, move
from tests.test_overtime_weekly import audits, client, create, rows, scope, snapshot  # noqa: F401
from tests.test_payroll_projection_audit import employment


def adjust(client, scope, entries, **options):
    h, eid = scope
    return client.post(
        f"/api/v1/employments/{eid}/overtime-rate",
        headers=h,
        json={
            **snapshot(entries),
            "payday_rule": RULE,
            "undo": False,
            **options,
        },
    )


def test_exact_snapshot_preview_edits_and_undo(client, scope):
    configure(client, scope)
    h, eid = scope
    url = f"/api/v1/employments/{eid}/overtime-entries"
    original = client.post(
        url,
        headers=h,
        json={
            "work_date": "2026-12-16",
            "hours": "2.55",
            "multiplier_bps": 15327,
            "notes": "Synthetic",
        },
    ).json()
    assert original["rate_change"] == {
        "pay_month": "2027-01-01",
        "multiplier_bps": 20000,
        "pay_pence": 255 * original["hourly_rate_pence"] * 2 // 100,
    }
    changed = adjust(client, scope, [original]).json()[0]
    assert changed["original_multiplier_bps"] == 15327
    assert changed["pay_pence"] == original["rate_change"]["pay_pence"]
    assert changed["rate_change"]["pay_pence"] == original["pay_pence"]
    assert adjust(client, scope, [original]).status_code == 409
    target = f"{url}/{original['id']}"
    for change in ({"multiplier_bps": 15000}, {"work_date": "2026-12-18"}, {"day_type": "sunday"}):
        assert client.patch(target, headers=h, json=change).status_code == 409
    assert client.delete(target, headers=h).status_code == 409
    edited = client.patch(target, headers=h, json={"notes": "Revised", "hours": "3.25"}).json()
    assert edited["original_multiplier_bps"] == 15327
    assert adjust(client, scope, [changed], undo=True).status_code == 409
    restored = adjust(client, scope, [edited], undo=True).json()[0]
    assert restored["multiplier_bps"] == 15327 and restored["original_multiplier_bps"] is None
    assert restored["notes"] == "Revised" and restored["hours"] == "3.25"
    assert adjust(client, scope, [original]).status_code == 409
    events = [
        (action, payload)
        for _, action, payload in audits(client)
        if action in ("double_time", "restore_overtime_rate")
    ]
    assert [p["previous_multiplier_bps"] for _, p in events] == [15327, 20000]


def test_week_cutoff_and_deferral(client, scope, monkeypatch):
    h, eid = scope
    refresh = payroll_automation.refresh
    monkeypatch.setattr(
        payroll_automation, "refresh", lambda s, e: refresh(s, e, today=date(2026, 12, 1))
    )
    response = client.patch(
        f"/api/v1/employments/{eid}",
        headers=h,
        json={"start_date": "2026-12-01", "payday_rule": RULE},
    )
    assert response.status_code == 200
    a = create(client, scope, "2026-12-14", "submitted")
    b = create(client, scope, "2026-12-15")
    c = create(client, scope, "2026-12-16", "approved")
    rejected = create(client, scope, "2026-12-17", "rejected")
    response = move(client, scope, [c])
    assert response.status_code == 200, response.text
    c = response.json()[0]
    assert c["rate_change"]["pay_month"] == "2027-02-01"
    week = {"week_start": "2026-12-14"}
    assert adjust(client, scope, [a, b], **week).status_code == 409
    assert adjust(client, scope, [a, b, c], payday_rule="last_day", **week).status_code == 409
    assert adjust(client, scope, [rejected]).status_code == 409
    assert adjust(client, scope, [a, b, c], **week).status_code == 200
    after = rows(client, scope)
    for old, new in zip([a, b, c], after[:3], strict=True):
        assert new["multiplier_bps"] == 20000
        for key in (
            "hours",
            "status",
            "notes",
            "work_date",
            "deferred_to",
            "hourly_rate_pence",
            "day_type",
        ):
            assert old[key] == new[key]
    assert after[-1] == rejected
    assert adjust(client, scope, after[:3], undo=True, **week).status_code == 200
    assert [r["pay_pence"] for r in rows(client, scope)] == [
        r["pay_pence"] for r in [a, b, c, rejected]
    ]


def test_cross_year_mixed_and_preexisting_override(client, scope):
    configure(client, scope)
    h, eid = scope
    week = {"week_start": "2026-12-28"}
    first = create(client, scope, "2026-12-29")
    sat = create(client, scope, "2027-01-02")
    sunday = create(client, scope, "2027-01-03")
    high = client.post(
        f"/api/v1/employments/{eid}/overtime-entries",
        headers=h,
        json={"work_date": "2026-12-30", "hours": 1, "multiplier_bps": 25000},
    ).json()
    for entry in [sunday, high]:
        assert entry["rate_change"] is None
        assert adjust(client, scope, [entry]).status_code == 409
    first = adjust(client, scope, [first]).json()[0]
    sat = adjust(client, scope, [sat], **week).json()[0]
    assert adjust(client, scope, [sat], undo=True, **week).status_code == 409
    assert adjust(client, scope, [first, sat], undo=True, **week).status_code == 200
    assert [r["multiplier_bps"] for r in rows(client, scope)] == [15000, 25000, 15000, 20000]


def test_concurrent_week_only_once_and_owner_only(client, scope):
    configure(client, scope)
    h, eid = scope
    entries = [create(client, scope, "2026-12-29"), create(client, scope, "2026-12-30")]
    other = client.post(
        "/api/v1/profiles", headers=h, json={"display_name": "Other", "role": "admin"}
    ).json()["id"]
    for headers in [{**h, "X-Profile-Id": str(other)}, {**h, "X-Household-Id": "999"}]:
        assert adjust(client, (headers, eid), entries).status_code in (403, 404)
    assert adjust(client, scope, entries * 2).status_code == 422
    assert adjust(client, scope, entries).status_code == 409
    gate = Barrier(2)

    def request(_):
        gate.wait(timeout=10)
        return adjust(client, scope, entries, week_start="2026-12-28").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(request, range(2))) == [200, 409]
    assert sum(a == "double_time" for _, a, _ in audits(client)) == 2


def test_payroll_and_dependent_income_round_trip(session, household, monkeypatch):
    today = date(2026, 5, 1)

    class Clock(date):
        @classmethod
        def today(cls):
            return date(2026, 7, 1)

    monkeypatch.setattr(om, "date", Clock)
    emp, account, _ = employment(session, household, start=today)
    emp.payday_rule = RULE
    emp.student_loan_plan = StudentLoanPlan.plan2
    emp.pension_mode = PensionMode.net_pay
    emp.pension_employee_bps = 500
    entry = ot.create_entry(
        session, emp, work_date=date(2026, 5, 10), hours=Decimal("12.25"), multiplier_bps=15000
    )
    ot.submit(entry)
    ot.approve(entry)
    refresh = payroll_automation.refresh
    monkeypatch.setattr(payroll_automation, "refresh", lambda s, e: refresh(s, e, today=today))
    assert not payroll_automation.refresh(session, emp)["issues"]
    first, second = list(session.scalars(select(PayrollRun).order_by(PayrollRun.pay_date)))[:2]

    def change(undo=False):
        with session.begin_nested():
            om.adjust_rate(
                session,
                emp,
                revisions={entry.id: entry.revision},
                week_start=None,
                payday_rule=RULE,
                undo=undo,
            )

    def amounts(run):
        income = session.scalars(
            select(ExpectedMovement).where(
                ExpectedMovement.source_type == ExpectedSource.payroll_run,
                ExpectedMovement.source_id == run.id,
                ExpectedMovement.account_id == account.id,
                ExpectedMovement.dismissed_at.is_(None),
            )
        ).one()
        assert income.amount_pence == run.net_pence
        return {
            **{c.kind.value: c.forecast_pence for c in run.components},
            "gross": run.gross_pence,
            "net": run.net_pence,
        }

    before, later = amounts(first), amounts(second)
    change()
    after = amounts(first)
    assert after["gross"] - before["gross"] == entry.pay_pence - before["overtime"]
    assert after["net"] > before["net"]
    for key in ("tax", "ni", "student_loan", "pension"):
        assert after[key] < before[key], key
    assert amounts(second)["gross"] == later["gross"]
    assert amounts(second)["net"] != later["net"]
    assert not second.forecast_stale
    change(True)
    assert (amounts(first), amounts(second)) == (before, later)
    first.components[0].actual_pence = 1
    session.flush()
    with pytest.raises(PayrollError, match="protected"):
        change()
    first.components[0].actual_pence = None
    first.status = PayrollRunStatus.reconciled
    session.flush()
    with pytest.raises(PayrollError, match="protected"):
        change()
    assert entry.original_multiplier_bps is None and amounts(first) == before


def test_week_rolls_back_on_second_audit_failure(client, scope, monkeypatch):
    from app.api.v1 import employments

    configure(client, scope)
    entries = [create(client, scope, day) for day in ("2026-12-29", "2026-12-30")]
    before = audits(client)
    emit = employments.emit

    def fail_second(*args, **kwargs):
        if args[5] == entries[1]["id"]:
            raise PayrollError("Synthetic audit failure")
        return emit(*args, **kwargs)

    monkeypatch.setattr(employments, "emit", fail_second)
    response = adjust(client, scope, entries, week_start="2026-12-28")
    assert response.status_code == 409 and "Synthetic audit failure" in response.text
    assert rows(client, scope) == entries
    assert audits(client) == before


def test_rate_preview_preserves_per_entry_floor(session, household):
    emp, _, _ = employment(session, household)
    work = date(2026, 1, 5)
    for _ in range(2):
        row = ot.create_entry(
            session,
            emp,
            work_date=work,
            hours=Decimal("0.5"),
            rate_pence=1001,
            multiplier_bps=15000,
        )
        assert row.pay_at(20000) == 1001
        ot.submit(row)
        ot.approve(row)
    session.flush()
    assert ot.approved_total_pence(session, emp.id, work, work) == 1500
