# ruff: noqa: F811
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.domain import overtime as ot
from app.domain import overtime_month as om
from app.domain import payroll_automation
from app.domain.payroll import PayrollError
from app.persistence.models import (
    Employment,
    ExpectedMovement,
    ExpectedSource,
    PayrollRun,
    PayrollRunStatus,
)
from tests.test_overtime_weekly import audits, client, create, rows, scope, snapshot  # noqa: F401
from tests.test_payroll_projection_audit import employment

RULE = '{"cutoff_day":15,"pay_rule":{"kind":"fixed_day","day":28}}'


def configure(client, scope):
    h, eid = scope
    response = client.patch(f"/api/v1/employments/{eid}", headers=h, json={"payday_rule": RULE})
    assert response.status_code == 200


def move(client, scope, entries, **options):
    h, eid = scope
    body = {**snapshot(entries), "payday_rule": RULE, **options}
    return client.post(f"/api/v1/employments/{eid}/overtime-pay-month", headers=h, json=body)


def test_cutoff_week_atomic_and_reversible(client, scope):
    configure(client, scope)
    a = create(client, scope, "2026-12-15", "submitted")
    b = create(client, scope, "2026-12-16")
    create(client, scope, "2026-12-17", "rejected")
    assert a["next_month"] == "2027-01-01" and b["next_month"] == "2027-02-01"
    week = dict(week_start="2026-12-14")
    assert move(client, scope, [a], **week).status_code == 409
    assert not any(r["deferred_to"] for r in rows(client, scope))
    assert move(client, scope, [a, b], payday_rule="last_day", **week).status_code == 409
    assert move(client, scope, [a, b], **week).status_code == 200
    first, second, skipped = rows(client, scope)
    assert not skipped["deferred_to"]
    for before, after in [(a, first), (b, second)]:
        assert after["deferred_to"] == before["next_month"]
        assert after["revision"] != before["revision"]
        for key in (
            "work_date",
            "status",
            "hours",
            "hourly_rate_pence",
            "pay_pence",
            "multiplier_bps",
        ):
            assert before[key] == after[key]
    assert move(client, scope, [a, b], **week).status_code == 409
    assert move(client, scope, [first], undo=True).status_code == 200
    assert move(client, scope, [second], undo=True, **week).status_code == 200
    assert not any(r["deferred_to"] for r in rows(client, scope))
    assert sum(event == "defer_pay_month" for _, event, _ in audits(client)) == 2


def test_owner_and_schedule(client, scope):
    h, eid = scope
    a = create(client, scope)
    assert move(client, scope, [a], payday_rule="last_day").status_code == 409
    configure(client, scope)
    other = client.post(
        "/api/v1/profiles", headers=h, json={"display_name": "Other", "role": "admin"}
    ).json()["id"]
    assert move(client, ({**h, "X-Profile-Id": str(other)}, eid), [a]).status_code in (403, 404)
    assert move(client, scope, [a, a]).status_code == 422
    assert move(client, scope, [a], week_start="2026-12-29").status_code == 409
    assert move(client, scope, [a]).status_code == 200
    response = client.patch(
        f"/api/v1/employments/{eid}/overtime-entries/{a['id']}",
        headers=h,
        json={"work_date": "2027-01-19"},
    )
    assert response.status_code == 409


def test_approved_move_rebuilds_income_once_and_preserves_protected_runs(
    session, household, monkeypatch
):
    today = date(2026, 11, 1)
    # Simulate a missed November payment reported in December.
    from app.domain import schedule

    class Clock(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 1)

    monkeypatch.setattr(schedule, "date", Clock)
    monkeypatch.setattr(om, "date", Clock)
    emp, account, _ = employment(session, household, start=today)
    emp.payday_rule = RULE
    entry = ot.create_entry(session, emp, work_date=date(2026, 11, 15), hours=Decimal(2))
    ot.submit(entry)
    ot.approve(entry)
    session.flush()
    refresh = payroll_automation.refresh
    monkeypatch.setattr(payroll_automation, "refresh", lambda s, e: refresh(s, e, today=today))
    assert not payroll_automation.refresh(session, emp)["issues"]
    first, second = list(session.scalars(select(PayrollRun).order_by(PayrollRun.pay_date)))[:2]

    def income(run):
        return (
            session.scalars(
                select(ExpectedMovement).where(
                    ExpectedMovement.account_id == account.id,
                    ExpectedMovement.source_type == ExpectedSource.payroll_run,
                    ExpectedMovement.source_id == run.id,
                    ExpectedMovement.dismissed_at.is_(None),
                )
            )
            .one()
            .amount_pence
        )

    def change(undo=False):
        with session.begin_nested():
            om.move(
                session,
                emp,
                revisions={entry.id: entry.revision},
                payday_rule=RULE,
                week_start=None,
                undo=undo,
            )

    before = (first.gross_pence, second.gross_pence, income(first), income(second))
    change()
    assert first.gross_pence == before[0] - entry.pay_pence
    assert second.gross_pence == before[1] + entry.pay_pence
    assert income(first) == first.net_pence < before[2]
    assert income(second) == second.net_pence > before[3]
    assert not ot.approved_entries(session, emp.id, first.period_start, first.period_end)
    assert ot.approved_entries(session, emp.id, second.period_start, second.period_end) == [entry]
    change(True)
    assert before == (first.gross_pence, second.gross_pence, income(first), income(second))
    second.status = PayrollRunStatus.reconciled
    session.flush()
    with pytest.raises(PayrollError, match="protected"):
        change()
    assert entry.deferred_to is None
    assert before == (first.gross_pence, second.gross_pence, income(first), income(second))


def test_monthly_only():
    emp = Employment(is_active=True, payday_rule="last_day")
    assert om.months(emp, date(2028, 2, 29)) == (date(2028, 2, 1), date(2028, 3, 1))
    emp.payday_rule = '{"kind":"weekly","weekday":4}'
    assert om.months(emp, date(2028, 2, 29)) == (None, None)
