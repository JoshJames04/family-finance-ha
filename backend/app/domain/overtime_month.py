"""Move the payroll attribution of overtime without changing the work record."""

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import overtime, pay_calendar, paydays, payroll_automation, payroll_rebuild
from app.domain.payroll import PayrollError
from app.persistence.models import (
    Confidence,
    Employment,
    ExpectedMovement,
    ExpectedSource,
    OvertimeEntry,
    OvertimeStatus,
    PayrollRun,
    PayrollRunStatus,
)


def months(employer: Employment, work: date) -> tuple[date | None, date | None]:
    raw = employer.payday_rule
    if not raw or employer.employment_type == "piecework" or not employer.is_active:
        return None, None
    try:
        if pay_calendar.parse_rule(raw).kind in (paydays.RuleKind.weekly, paydays.RuleKind.nightly):
            return None, None
        normal = work.replace(day=1)
        if "cutoff_day" in raw:
            window = pay_calendar.period_for_entry(pay_calendar.parse_calendar(raw), work)
            normal = date(window.year, window.month, 1)
        following = (normal.replace(day=28) + timedelta(days=4)).replace(day=1)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None, None
    if employer.end_date and following > employer.end_date:
        return normal, None
    return normal, following


def move(
    session: Session,
    employer: Employment,
    *,
    revisions: dict[int, str],
    week_start: date | None,
    payday_rule: str,
    undo: bool,
) -> list[OvertimeEntry]:
    """Caller owns the transaction, including forecast updates and audit events."""
    overtime.lock_entries(session, employer.id)
    session.refresh(employer)
    if employer.payday_rule != payday_rule:
        raise PayrollError("Payroll settings changed. Refresh and confirm again.")
    query = select(OvertimeEntry).where(OvertimeEntry.employment_id == employer.id)
    if week_start is None:
        if len(revisions) != 1:
            raise PayrollError("Select one entry or a complete week.")
        query = query.where(OvertimeEntry.id.in_(revisions.keys()))
    else:
        if week_start.weekday() or week_start > date.max - timedelta(days=6):
            raise PayrollError("Select a week starting on Monday.")
        query = query.where(
            OvertimeEntry.work_date.between(week_start, week_start + timedelta(days=6))
        )
    rows = list(session.scalars(query.execution_options(populate_existing=True)))
    eligible = [
        row
        for row in rows
        if (row.deferred_to is not None) == undo
        and (undo or row.status is not OvertimeStatus.rejected)
    ]
    if not eligible or {row.id: row.revision for row in eligible} != revisions:
        raise PayrollError("Overtime changed. Refresh and confirm again.")

    affected: set[date] = set()
    targets: dict[int, date | None] = {}
    for row in eligible:
        normal, following = months(employer, row.work_date)
        target = row.deferred_to if undo else following
        if not normal or not target:
            raise PayrollError("Check the monthly payday and employment dates first.")
        affected.update((row.work_date, normal, target))
        targets[row.id] = None if undo else target

    # Match both the original work window and the payroll month. A changed
    # cutoff or an adjusted cash date must not bypass independent evidence.
    runs = list(
        session.scalars(
            select(PayrollRun).where(
                PayrollRun.employment_id == employer.id,
                PayrollRun.status != PayrollRunStatus.corrected,
            )
        )
    )
    touched = [r for r in runs if any(r.period_start <= d <= r.period_end for d in affected)]
    if payroll_rebuild.protected_run_ids(session, touched):
        raise PayrollError(
            "This move affects protected payroll. Check the payslip or payment first."
        )
    for row in eligible:
        row.deferred_to = targets[row.id]
        row.updated_at = overtime._revision_time(row)
    session.flush()
    if any(row.status is OvertimeStatus.approved for row in eligible):
        # A missed payment can be reported after payday. Normal refresh only
        # rematerialises future income. Keep existing open estimates in step,
        # without creating historical income or reviving dismissed movements.
        previous = {run.id: run.net_pence for run in touched}
        for run in touched:
            run.forecast_stale = True
        result = payroll_automation.refresh(session, employer)
        if any(run.forecast_stale for run in touched) or result["issues"]:
            raise PayrollError("Check Salary before moving overtime. No entries were moved.")
        for run in touched:
            if run.pay_date >= date.today():
                continue
            for movement in session.scalars(
                select(ExpectedMovement).where(
                    ExpectedMovement.household_id == employer.household_id,
                    ExpectedMovement.source_type == ExpectedSource.payroll_run,
                    ExpectedMovement.source_id == run.id,
                    ExpectedMovement.expected_date == run.pay_date,
                    ExpectedMovement.account_id == employer.paid_into_account_id,
                    ExpectedMovement.confidence == Confidence.estimated,
                    ExpectedMovement.amount_pence == previous[run.id],
                    ExpectedMovement.dismissed_at.is_(None),
                )
            ):
                movement.amount_pence = run.net_pence
        session.flush()
    return eligible
