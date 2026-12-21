"""Employments: CRUD + effective-dated salary/tax-code revisions +
overtime entries."""

from __future__ import annotations

import calendar
import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import schemas
from app.api.audit import emit
from app.api.deps import ActorDep, HouseholdDep, ProfileDep, SessionDep
from app.api.payroll_scope import authorize_employment
from app.domain import (
    bonuses,
    overtime_month,
    overtime_pay,
    pay_calendar,
    paydays,
    payroll_automation,
    payroll_evidence,
    payroll_rebuild,
    payrun,
    rbac,
    schedule,
)
from app.domain import budgets as budget_dom
from app.domain import overtime as ot
from app.domain import payroll as dom
from app.persistence.models import (
    Account,
    Budget,
    Confidence,
    DayType,
    DeliveryCharge,
    DeliveryEntry,
    Employment,
    EmploymentBonus,
    ExpectedMovement,
    ExpectedSource,
    OvertimeEntry,
    OvertimeStatus,
    PayrollRun,
    PayrollRunStatus,
    SalaryRevision,
    UserProfile,
)

router = APIRouter(
    prefix="/employments", tags=["employments"], dependencies=[Depends(authorize_employment)]
)


def _get(session: Session, household_id: int, emp_id: int) -> Employment:
    e = session.get(Employment, emp_id)
    if e is None or e.household_id != household_id:
        raise HTTPException(404, f"employment {emp_id} not found")
    return e


@router.get("", response_model=schemas.Page[schemas.EmploymentOut])
def list_employments(
    household: HouseholdDep,
    session: SessionDep,
    profile: ProfileDep,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> schemas.Page[schemas.EmploymentOut]:
    stmt = select(Employment).where(Employment.household_id == household.id)
    if profile is not None and not rbac.can(profile, rbac.Action.admin):
        stmt = stmt.where(Employment.profile_id == profile.id)
        if not rbac.visible(profile.id, profile):
            stmt = stmt.where(Employment.id == -1)
    total = len(list(session.execute(stmt).scalars().all()))
    rows = (
        session.execute(stmt.order_by(Employment.id).offset((page - 1) * size).limit(size))
        .scalars()
        .all()
    )
    return schemas.Page(
        items=[schemas.EmploymentOut.model_validate(e) for e in rows],
        total=total,
        page=page,
        size=size,
    )


@router.post("", response_model=schemas.EmploymentOut, status_code=201)
def create_employment(
    body: schemas.EmploymentIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.EmploymentOut:
    if body.initial_shares_owned and body.initial_salary is None:
        raise HTTPException(422, "initial shares require an initial salary revision")
    if (not rbac.write_allowed(body.profile_id, profile)
            or (profile is not None and profile.id != body.profile_id)):
        raise HTTPException(403, "role cannot mutate this scope")
    p = session.get(UserProfile, body.profile_id)
    if p is None or p.household_id != household.id:
        raise HTTPException(404, f"profile {body.profile_id} not found")
    prior: Employment | None = None
    replacement_end: date | None = None
    if body.replaces_employment_id is not None:
        prior = _get(session, household.id, body.replaces_employment_id)
        if prior.profile_id != p.id:
            raise HTTPException(422, "replacement employment must share the member")
        if prior.end_date is not None:
            raise HTTPException(422, "replacement employment is already ended")
        if not body.replacement_confirmed:
            raise HTTPException(422, "replacement end-date confirmation is required")
        if body.start_date is None:
            raise HTTPException(422, "replacement requires a start date")
        replacement_end = body.replacement_end_date or (body.start_date - timedelta(days=1))
        if replacement_end >= body.start_date:
            raise HTTPException(422, "prior employment must end before the new start")
    if (
        body.start_date
        and body.initial_salary_effective_date
        and body.initial_salary_effective_date < body.start_date
    ):
        raise HTTPException(422, "salary effective date cannot precede employment start")
    if body.paid_into_account_id is not None:
        acct = session.get(Account, body.paid_into_account_id)
        if (
            acct is None
            or acct.household_id != household.id
            or not rbac.visible(acct.owner_profile_id, profile)
            or not rbac.write_allowed(acct.owner_profile_id, profile)
        ):
            raise HTTPException(404, "paid-into account not found")
    e = Employment(
        household_id=household.id,
        profile_id=p.id,
        employer=body.employer,
        share_payment_method=body.share_payment_method,
        salary_policy=body.salary_policy,
        overtime_rounding=body.overtime_rounding,
        employment_type=body.employment_type,
        jurisdiction=body.jurisdiction,
        ni_category=body.ni_category,
        student_loan_plan=body.student_loan_plan,
        pension_scheme_ref=body.pension_scheme_ref,
        contracted_hours=body.contracted_hours,
        payday_rule=body.payday_rule,
        paid_into_account_id=body.paid_into_account_id,
        pension_mode=body.pension_mode,
        pension_employee_bps=body.pension_employee_bps,
        pension_fixed_pence=body.pension_fixed_pence,
        work_days_per_week=body.work_days_per_week,
        start_date=body.start_date,
        deduction_mode=body.deduction_mode,
        overtime_multipliers=json.dumps(
            {k.value: int(v) for k, v in (body.overtime_multipliers or {}).items()}
        ),
    )
    dom.create_employment(session, e)
    if body.initial_salary is not None:
        dom.add_salary_revision(
            session,
            e,
            body.initial_salary_effective_date or body.start_date or date.today(),
            body.initial_salary.pence,
            shares_owned=body.initial_shares_owned,
        )
    if body.initial_tax_code is not None:
        dom.add_tax_code_revision(
            session,
            e,
            body.initial_salary_effective_date or body.start_date or date.today(),
            body.initial_tax_code,
        )
    if prior is not None and replacement_end is not None:
        prior.end_date = replacement_end
        dom.invalidate_forecasts(session, prior.id)
        session.flush()
        payroll_automation.refresh(session, prior)
    payroll_automation.refresh(session, e)
    schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    emit(
        session,
        household.id,
        actor,
        "create",
        "employment",
        e.id,
        {"profile_id": p.id, "employer": e.employer, "overtime_rounding": e.overtime_rounding},
    )
    return schemas.EmploymentOut.model_validate(e)


@router.delete("/{emp_id}", status_code=204)
def delete_employment(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> None:
    """Remove an employment that has no payroll runs or overtime —
    a wrong/fake entry. Once it carries history it can only be
    end-dated (PATCH end_date), never deleted (issue #304)."""
    e = _get(session, household.id, emp_id)
    has_runs = session.execute(
        select(PayrollRun.id).where(PayrollRun.employment_id == e.id).limit(1)
    ).first()
    has_ot = session.execute(
        select(OvertimeEntry.id).where(OvertimeEntry.employment_id == e.id).limit(1)
    ).first()
    has_delivery = session.execute(
        select(DeliveryEntry.id).where(DeliveryEntry.employment_id == e.id).limit(1)
    ).first()
    if has_runs is not None or has_ot is not None or has_delivery is not None:
        raise HTTPException(
            409,
            "employment has payroll runs, overtime or work history — "
            "set an end_date instead of deleting",
        )
    e.is_active = False
    payroll_automation.refresh(session, e)
    for tax_rev in list(e.tax_code_revisions):
        session.delete(tax_rev)
    for rev in list(e.salary_revisions):
        session.delete(rev)
    session.delete(e)
    session.flush()
    schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    emit(session, household.id, actor, "delete", "employment", emp_id, {"employer": e.employer})


def _shift_year(d: date, year: int) -> date:
    """Same month/day one year on, clamped for Feb 29."""
    try:
        return d.replace(year=year)
    except ValueError:
        return d.replace(year=year, day=28)


@router.post("/prepare-year", response_model=schemas.PrepareYearOut, status_code=201)
def prepare_year(
    body: schemas.PrepareYearIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.PrepareYearOut:
    """Roll the year forward (issue #304): forecast payroll runs for
    every employment active in the year + budget structure copied
    forward one year. Idempotent — existing runs/budgets skip."""
    year = body.year
    warnings: list[str] = []
    runs_created = runs_skipped = budgets_created = 0
    emps = session.scalars(select(Employment).where(Employment.household_id == household.id)).all()
    for e in emps:
        if (not rbac.write_allowed(e.profile_id, profile)
                or (profile is not None and profile.id != e.profile_id)):
            continue
        if not e.is_active:
            continue
        employment_start = e.start_date
        if employment_start is None and e.salary_revisions:
            employment_start = min(revision.effective_date for revision in e.salary_revisions)
        if not e.payday_rule:
            warnings.append(f"{e.employer}: no payday rule — runs skipped")
            continue
        try:
            rule = pay_calendar.parse_rule(e.payday_rule)
        except (ValueError, KeyError):
            # legacy shorthand (e.g. "last_friday")
            if e.payday_rule == "last_friday":
                rule = paydays.PaydayRule(
                    kind=paydays.RuleKind.nth_weekday,
                    weekday=4,
                    nth=-1,
                    adjust=paydays.ShiftPolicy.none,
                )
            else:
                warnings.append(f"{e.employer}: unrecognised payday rule — skipped")
                continue
        if rule.kind is paydays.RuleKind.weekly:
            # weekly pay → one run per ISO week in the year
            assert rule.weekday is not None
            first = date(year, 1, 1)
            first += timedelta(days=(rule.weekday - first.weekday()) % 7)
            pd = first
            while pd <= date(year, 12, 31):
                start = pd - timedelta(days=6)
                end = pd
                if employment_start is not None and start < employment_start:
                    start = employment_start
                if e.end_date is not None and end > e.end_date:
                    end = e.end_date
                if end < start:
                    pd += timedelta(days=7)
                    continue
                if e.employment_type == "piecework":
                    has_work = session.scalar(
                        select(DeliveryEntry.id)
                        .where(
                            DeliveryEntry.employment_id == e.id,
                            DeliveryEntry.work_date >= start,
                            DeliveryEntry.work_date <= end,
                            DeliveryEntry.source_transaction_id.is_(None),
                        )
                        .limit(1)
                    )
                    if has_work is None:
                        pd += timedelta(days=7)
                        continue
                exists = session.execute(
                    select(PayrollRun.id)
                    .where(
                        PayrollRun.employment_id == e.id,
                        PayrollRun.period_start == start,
                        PayrollRun.period_end == end,
                        PayrollRun.corrects_id.is_(None),
                    )
                    .limit(1)
                ).first()
                if exists is not None:
                    runs_skipped += 1
                    pd += timedelta(days=7)
                    continue
                try:
                    r = payrun.generate(
                        session, e, start=start, end=end, pay_date=pd, allow_stale_rules=True
                    )
                except (dom.PayrollError, ValueError) as error:
                    warnings.append(f"{e.employer}: {error}")
                    pd += timedelta(days=7)
                    continue
                schedule.rematerialize_payroll_run(session, r)
                runs_created += 1
                pd += timedelta(days=7)
            continue
        if rule.kind is paydays.RuleKind.nightly:
            if e.deduction_mode == "paye":
                warnings.append(
                    f"{e.employer}: nightly PAYE requires weekly aggregation; "
                    "choose gross-only for cash-in-hand work"
                )
                continue
            entries = session.scalars(
                select(DeliveryEntry)
                .where(
                    DeliveryEntry.employment_id == e.id,
                    DeliveryEntry.work_date >= date(year, 1, 1),
                    DeliveryEntry.work_date <= date(year, 12, 31),
                    DeliveryEntry.source_transaction_id.is_(None),
                )
                .order_by(DeliveryEntry.work_date)
            ).all()
            for work_date in sorted({entry.work_date for entry in entries}):
                if employment_start is not None and work_date < employment_start:
                    continue
                if e.end_date is not None and work_date > e.end_date:
                    continue
                exists = session.execute(
                    select(PayrollRun.id)
                    .where(
                        PayrollRun.employment_id == e.id,
                        PayrollRun.period_start == work_date,
                        PayrollRun.period_end == work_date,
                        PayrollRun.corrects_id.is_(None),
                    )
                    .limit(1)
                ).first()
                if exists is not None:
                    runs_skipped += 1
                    continue
                try:
                    r = payrun.generate(
                        session,
                        e,
                        start=work_date,
                        end=work_date,
                        pay_date=work_date,
                        allow_stale_rules=True,
                    )
                except (dom.PayrollError, ValueError) as error:
                    warnings.append(f"{e.employer}: {error}")
                    continue
                schedule.rematerialize_payroll_run(session, r)
                runs_created += 1
            continue
        for m in range(1, 13):
            month_start = date(year, m, 1)
            end = date(year, m, calendar.monthrange(year, m)[1])
            cutoff_salary = "cutoff_day" in e.payday_rule and e.salary_policy == "equal_monthly"
            work_start = month_start
            if "cutoff_day" in e.payday_rule:
                window = pay_calendar.period(pay_calendar.parse_calendar(e.payday_rule), year, m)
                work_start = window.start
                if not cutoff_salary:
                    month_start, end = window.start, window.cutoff
            if employment_start is not None and end < employment_start:
                continue
            start = max(month_start, employment_start or month_start)
            # A leaver can still have final overtime in the next month's
            # cutoff window, including January after a December departure.
            if e.end_date is not None and (work_start if cutoff_salary else start) > e.end_date:
                break
            if e.end_date is not None and end > e.end_date and not cutoff_salary:
                end = e.end_date
            if (
                cutoff_salary
                and e.end_date is not None
                and e.end_date < month_start
                and not ot.approved_total_pence(session, e.id, work_start, e.end_date)
            ):
                continue  # No salary or approved final overtime to pay.
            if e.employment_type == "piecework":
                has_work = session.scalar(
                    select(DeliveryEntry.id)
                    .where(
                        DeliveryEntry.employment_id == e.id,
                        DeliveryEntry.work_date >= start,
                        DeliveryEntry.work_date <= end,
                        DeliveryEntry.source_transaction_id.is_(None),
                    )
                    .limit(1)
                )
                if has_work is None:
                    continue
            existing_ids = set(
                session.scalars(select(PayrollRun.id).where(PayrollRun.employment_id == e.id))
            )
            try:
                r = payrun.generate(
                    session,
                    e,
                    start=start,
                    end=end,
                    pay_date=paydays.pay_date(rule, year, m),
                    allow_stale_rules=True,
                )
            except (dom.PayrollError, ValueError) as error:
                warnings.append(f"{e.employer}: {error}")
                continue
            schedule.rematerialize_payroll_run(session, r)
            if r.id in existing_ids:
                runs_skipped += 1
            else:
                runs_created += 1
        # Real runs now cover their paydays — drop the projected rows.
        payroll_automation.refresh(session, e)
    for b in session.scalars(select(Budget).where(Budget.household_id == household.id)).all():
        if b.end_date.year != year - 1:
            continue  # only budgets ending last year
        new_start, new_end = _shift_year(b.start_date, year), _shift_year(b.end_date, year)
        clash = session.execute(
            select(Budget.id)
            .where(
                Budget.household_id == household.id,
                Budget.owner_profile_id == b.owner_profile_id,
                Budget.start_date == new_start,
                Budget.end_date == new_end,
            )
            .limit(1)
        ).first()
        if clash is not None:
            continue  # already prepared
        _, w = budget_dom.copy_forward(session, b, b.name, new_start, new_end)
        warnings += w
        budgets_created += 1
    emit(
        session,
        household.id,
        actor,
        "prepare_year",
        "household",
        household.id,
        {"year": year, "runs_created": runs_created, "budgets_created": budgets_created},
    )
    return schemas.PrepareYearOut(
        year=year,
        runs_created=runs_created,
        runs_skipped=runs_skipped,
        budgets_created=budgets_created,
        warnings=warnings,
    )


@router.post("/{emp_id}/refresh-payroll", response_model=schemas.PayrollRefreshOut)
def refresh_payroll(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
    profile: ProfileDep,
) -> dict[str, object]:
    e = _get(session, household.id, emp_id)
    if profile is not None and e.profile_id != profile.id:
        raise HTTPException(403, "only the payroll owner may refresh payroll")
    return payroll_automation.refresh(session, e)


@router.get("/{emp_id}", response_model=schemas.EmploymentOut)
def get_employment(
    emp_id: int, household: HouseholdDep, session: SessionDep
) -> schemas.EmploymentOut:
    return schemas.EmploymentOut.model_validate(_get(session, household.id, emp_id))


@router.patch("/{emp_id}", response_model=schemas.EmploymentOut)
def patch_employment(
    emp_id: int,
    body: schemas.EmploymentPatch,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.EmploymentOut:
    e = _get(session, household.id, emp_id)
    changed = body.model_dump(exclude_unset=True)
    if "overtime_rounding" in changed:
        if changed["overtime_rounding"] is None:
            raise HTTPException(422, "overtime rounding method cannot be empty")
        ot.lock_entries(session, emp_id)
        session.refresh(e)
    prior_method = e.overtime_rounding
    rounding_changed = changed.get("overtime_rounding", prior_method) != prior_method
    destination_changed = (
        changed.get("paid_into_account_id", e.paid_into_account_id) != e.paid_into_account_id
    )
    if "share_payment_method" in changed and changed["share_payment_method"] is None:
        raise HTTPException(422, "share payment method cannot be empty")
    if (
        "end_date" in changed
        and changed["end_date"] is not None
        and e.start_date is not None
        and changed["end_date"] < e.start_date
    ):
        raise HTTPException(422, "employment end date cannot precede start date")
    if "overtime_multipliers" in changed:
        changed["overtime_multipliers"] = json.dumps(
            {DayType(k).value: int(v) for k, v in (changed["overtime_multipliers"] or {}).items()}
        )
    if "paid_into_account_id" in changed and changed["paid_into_account_id"] is not None:
        acct = session.get(Account, changed["paid_into_account_id"])
        if (
            acct is None
            or acct.household_id != household.id
            or not rbac.visible(acct.owner_profile_id, profile)
            or not rbac.write_allowed(acct.owner_profile_id, profile)
        ):
            raise HTTPException(404, "paid-into account not found")
    runs = list(session.scalars(select(PayrollRun).where(PayrollRun.employment_id == e.id)))
    protected = payroll_rebuild.protected_run_ids(session, runs)
    if "payday_rule" in changed and changed["payday_rule"] != e.payday_rule:
        # Capture the old calendar before changing it, including legacy imports.
        for run in runs:
            if run.status is PayrollRunStatus.forecast and run.id not in protected:
                try:
                    snapshot = json.loads(run.calculation_inputs or "{}")
                except (ValueError, TypeError):
                    snapshot = {}
                if not isinstance(snapshot, dict):
                    snapshot = {}
                snapshot.setdefault("payday_rule", e.payday_rule)
                snapshot.setdefault("payroll_month", run.period_end.replace(day=1).isoformat())
                run.calculation_inputs = json.dumps(snapshot, sort_keys=True)
    for k, v in changed.items():
        setattr(e, k, v)
    session.flush()
    for run in runs:
        if run.status is PayrollRunStatus.forecast and run.id not in protected:
            run.forecast_stale = True
    # Include an open, elapsed pay period awaiting its first payslip.
    previous = {r.id: r.net_pence for r in runs if r.id not in protected}
    payroll_automation.refresh(session, e)
    if rounding_changed:
        overtime_month.sync_elapsed(session, e, runs, previous)
    if {"payday_rule", "start_date", "end_date", "is_active"} & changed.keys():
        schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    if destination_changed:
        for r in runs:
            schedule.rematerialize_payroll_run(session, r)
    emit(
        session,
        household.id,
        actor,
        "update",
        "employment",
        e.id,
        {**{k: str(v) for k, v in changed.items()},
         **({"previous_overtime_rounding": prior_method} if rounding_changed else {})},
    )
    return schemas.EmploymentOut.model_validate(e)


@router.get("/{emp_id}/salary-revisions", response_model=list[schemas.SalaryRevisionOut])
def list_salary_revisions(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
) -> list[schemas.SalaryRevisionOut]:
    e = _get(session, household.id, emp_id)
    return [schemas.SalaryRevisionOut.model_validate(r) for r in e.salary_revisions]


@router.get("/{emp_id}/bonuses", response_model=list[schemas.EmploymentBonusOut])
def list_bonuses(
    emp_id: int, household: HouseholdDep, session: SessionDep
) -> list[schemas.EmploymentBonusOut]:
    e = _get(session, household.id, emp_id)
    return [
        schemas.EmploymentBonusOut.model_validate(row)
        for row in session.scalars(
            select(EmploymentBonus)
            .where(EmploymentBonus.employment_id == e.id)
            .order_by(EmploymentBonus.pay_month.desc(), EmploymentBonus.id)
        )
    ]


def _save_bonus(
    emp_id: int,
    body: schemas.EmploymentBonusIn,
    household_id: int,
    session: Session,
    profile: UserProfile | None,
    existing: EmploymentBonus | None = None,
) -> EmploymentBonus:
    if profile is not None and profile.id != _get(session, household_id, emp_id).profile_id:
        raise HTTPException(403, "only the payroll owner may change bonuses")
    return bonuses.save(
        session,
        _get(session, household_id, emp_id),
        pay_month=body.pay_month,
        label=body.label,
        salary_percentage=body.salary_percentage,
        share_value_pence=body.share_value.pence if body.share_value is not None else None,
        manual_pence=body.manual_amount.pence,
        existing=existing,
    )


def _bonus(session: Session, emp_id: int, bonus_id: int) -> EmploymentBonus:
    row = session.get(EmploymentBonus, bonus_id)
    if row is None or row.employment_id != emp_id:
        raise HTTPException(404, "bonus not found")
    return row


@router.post("/{emp_id}/bonuses", response_model=schemas.EmploymentBonusOut, status_code=201)
def add_bonus(
    emp_id: int,
    body: schemas.EmploymentBonusIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.EmploymentBonusOut:
    row = _save_bonus(emp_id, body, household.id, session, profile)
    emit(
        session,
        household.id,
        actor,
        "create",
        "employment_bonus",
        row.id,
        {"employment_id": emp_id},
    )
    return schemas.EmploymentBonusOut.model_validate(row)


@router.patch("/{emp_id}/bonuses/{bonus_id}", response_model=schemas.EmploymentBonusOut)
def edit_bonus(
    emp_id: int,
    bonus_id: int,
    body: schemas.EmploymentBonusIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.EmploymentBonusOut:
    row = _save_bonus(
        emp_id, body, household.id, session, profile, _bonus(session, emp_id, bonus_id)
    )
    emit(
        session,
        household.id,
        actor,
        "update",
        "employment_bonus",
        row.id,
        {"employment_id": emp_id},
    )
    return schemas.EmploymentBonusOut.model_validate(row)


@router.delete("/{emp_id}/bonuses/{bonus_id}", status_code=204)
def delete_bonus(
    emp_id: int,
    bonus_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> None:
    if profile is not None and profile.id != _get(session, household.id, emp_id).profile_id:
        raise HTTPException(403, "only the payroll owner may change bonuses")
    bonuses.remove(session, _get(session, household.id, emp_id), _bonus(session, emp_id, bonus_id))
    emit(
        session,
        household.id,
        actor,
        "delete",
        "employment_bonus",
        bonus_id,
        {"employment_id": emp_id},
    )


@router.post(
    "/{emp_id}/salary-revisions", response_model=schemas.SalaryRevisionOut, status_code=201
)
def add_salary_revision(
    emp_id: int,
    body: schemas.SalaryRevisionIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.SalaryRevisionOut:
    e = _get(session, household.id, emp_id)
    rev = dom.add_salary_revision(
        session,
        e,
        body.effective_date,
        body.annual_salary.pence,
        body.notes,
        shares_owned=body.shares_owned,
    )
    payroll_automation.refresh(session, e)
    if e.start_date is None:
        session.expire(e, ["salary_revisions"])
        schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    emit(
        session,
        household.id,
        actor,
        "create",
        "salary_revision",
        rev.id,
        {"employment_id": e.id, "effective_date": str(rev.effective_date)},
    )
    return schemas.SalaryRevisionOut.model_validate(rev)


def _get_revision(session: Session, household_id: int, emp_id: int, rev_id: int) -> SalaryRevision:
    e = _get(session, household_id, emp_id)
    rev = session.get(SalaryRevision, rev_id)
    if rev is None or rev.employment_id != e.id:
        raise HTTPException(404, f"salary revision {rev_id} not found")
    return rev


@router.patch("/{emp_id}/salary-revisions/{rev_id}", response_model=schemas.SalaryRevisionOut)
def patch_salary_revision(
    emp_id: int,
    rev_id: int,
    body: schemas.SalaryRevisionPatch,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.SalaryRevisionOut:
    rev = _get_revision(session, household.id, emp_id, rev_id)
    previous_pay = (rev.effective_date, rev.annual_salary_pence)
    changed = body.model_dump(exclude_unset=True)
    dom.update_salary_revision(
        session,
        rev,
        effective_date=changed.get("effective_date"),
        annual_pence=body.annual_salary.pence if body.annual_salary is not None else None,
        shares_owned=body.shares_owned,
        notes=changed.get("notes", ...),
    )
    if (rev.effective_date, rev.annual_salary_pence) != previous_pay:
        e = _get(session, household.id, emp_id)
        payroll_automation.refresh(session, e)
        if e.start_date is None and rev.effective_date != previous_pay[0]:
            session.expire(e, ["salary_revisions"])
            schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    emit(
        session,
        household.id,
        actor,
        "update",
        "salary_revision",
        rev.id,
        {k: str(v) for k, v in changed.items()},
    )
    return schemas.SalaryRevisionOut.model_validate(rev)


@router.delete("/{emp_id}/salary-revisions/{rev_id}", status_code=204)
def delete_salary_revision(
    emp_id: int,
    rev_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> None:
    rev = _get_revision(session, household.id, emp_id, rev_id)
    dom.delete_salary_revision(session, rev)
    e = _get(session, household.id, emp_id)
    payroll_automation.refresh(session, e)
    if e.start_date is None:
        session.expire(e, ["salary_revisions"])
        schedule.rematerialize_payday_transfers(session, household.id, e.profile_id)
    emit(
        session,
        household.id,
        actor,
        "delete",
        "salary_revision",
        rev_id,
        {"employment_id": emp_id, "effective_date": str(rev.effective_date)},
    )


@router.get("/{emp_id}/tax-code-revisions", response_model=list[schemas.TaxCodeRevisionOut])
def list_tax_code_revisions(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
) -> list[schemas.TaxCodeRevisionOut]:
    e = _get(session, household.id, emp_id)
    return [schemas.TaxCodeRevisionOut.model_validate(r) for r in e.tax_code_revisions]


@router.post(
    "/{emp_id}/tax-code-revisions", response_model=schemas.TaxCodeRevisionOut, status_code=201
)
def add_tax_code_revision(
    emp_id: int,
    body: schemas.TaxCodeRevisionIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.TaxCodeRevisionOut:
    e = _get(session, household.id, emp_id)
    rev = dom.add_tax_code_revision(session, e, body.effective_date, body.tax_code, body.notes)
    payroll_automation.refresh(session, e)
    emit(
        session,
        household.id,
        actor,
        "create",
        "tax_code_revision",
        rev.id,
        {"employment_id": e.id, "effective_date": str(rev.effective_date)},
    )
    return schemas.TaxCodeRevisionOut.model_validate(rev)


@router.get("/{emp_id}/salary", response_model=schemas.SalaryAtOut)
def salary_at(
    emp_id: int,
    on: Annotated[date, Query()],
    household: HouseholdDep,
    session: SessionDep,
) -> schemas.SalaryAtOut:
    e = _get(session, household.id, emp_id)
    annual = dom.salary_at(session, e.id, on)
    return schemas.SalaryAtOut(
        on=on,
        annual_salary_pence=annual,
        hourly_rate_pence=dom.hourly_rate_pence(annual, Decimal(str(e.contracted_hours))),
    )


@router.get("/{emp_id}/gross", response_model=schemas.GrossPeriodOut)
def gross_for_period(
    emp_id: int,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
    household: HouseholdDep,
    session: SessionDep,
) -> schemas.GrossPeriodOut:
    e = _get(session, household.id, emp_id)
    return schemas.GrossPeriodOut(
        start=start, end=end, gross_pence=dom.gross_for_period(session, e.id, start, end)
    )


def _entry(session: Session, emp_id: int, entry_id: int) -> OvertimeEntry:
    o = session.get(OvertimeEntry, entry_id, populate_existing=True)
    if o is None or o.employment_id != emp_id:
        raise HTTPException(404, f"overtime entry {entry_id} not found")
    return o


def _piecework(session: Session, household_id: int, emp_id: int) -> Employment:
    e = _get(session, household_id, emp_id)
    if e.employment_type != "piecework":
        raise HTTPException(409, f"employment {emp_id} is not a piecework employment")
    return e


def _sync_delivery_run(session: Session, e: Employment, work_date: date) -> None:
    """Keep the forecast payroll run covering work_date in step with
    logged piecework (issue #305 — deliveries feed payroll)."""
    try:
        new_run, old_run = payrun.sync_piecework_run(session, e, work_date)
    except dom.PayrollError as error:
        raise HTTPException(409, str(error)) from error
    previous_estimate = None
    if old_run is not None:
        if new_run is not None and new_run.pay_date == old_run.pay_date:
            previous_estimate = session.scalar(select(ExpectedMovement.amount_pence).where(
                ExpectedMovement.source_type == ExpectedSource.payroll_run,
                ExpectedMovement.source_id == old_run.id,
                ExpectedMovement.expected_date == new_run.pay_date,
                ExpectedMovement.account_id == e.paid_into_account_id,
                ExpectedMovement.confidence == Confidence.estimated))
        schedule.rematerialize_payroll_run(session, old_run)
    if new_run is not None:
        schedule.rematerialize_payroll_run(session, new_run, previous_estimate=previous_estimate)


@router.get("/{emp_id}/deliveries", response_model=list[schemas.DeliveryOut])
def list_deliveries(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
) -> list[schemas.DeliveryOut]:
    e = _piecework(session, household.id, emp_id)
    rows = (
        session.execute(
            select(DeliveryEntry)
            .where(DeliveryEntry.employment_id == e.id)
            .order_by(DeliveryEntry.work_date)
        )
        .scalars()
        .all()
    )
    return [schemas.DeliveryOut.model_validate(r) for r in rows]


@router.post("/{emp_id}/deliveries", response_model=schemas.DeliveryOut, status_code=201)
def create_delivery(
    emp_id: int,
    body: schemas.DeliveryIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.DeliveryOut:
    e = _piecework(session, household.id, emp_id)
    if e.end_date is not None and body.work_date > e.end_date:
        raise HTTPException(422, f"work date is after employment end date {e.end_date}")
    if body.hours == 0 and body.deliveries == 0 and not body.charges:
        raise HTTPException(422, "a shift needs hours, deliveries or both")
    d = DeliveryEntry(
        employment_id=e.id,
        work_date=body.work_date,
        hours=body.hours,
        hourly_rate_pence=(body.hourly_rate.pence if body.hourly_rate else 0),
        deliveries=body.deliveries,
        delivery_rate_pence=(body.delivery_rate.pence if body.delivery_rate else 0),
        tips_pence=body.tips.pence if body.tips else 0,
        notes=body.notes,
    )
    session.add(d)
    session.flush()
    d.charges = [
        DeliveryCharge(amount_pence=charge.amount.pence, label=charge.label)
        for charge in body.charges
    ]
    session.flush()
    _sync_delivery_run(session, e, d.work_date)
    emit(
        session,
        household.id,
        actor,
        "create",
        "delivery_entry",
        d.id,
        {"employment_id": e.id, "work_date": str(d.work_date), "pay_pence": d.pay_pence},
    )
    return schemas.DeliveryOut.model_validate(d)


@router.patch("/{emp_id}/deliveries/{entry_id}", response_model=schemas.DeliveryOut)
def patch_delivery(
    emp_id: int,
    entry_id: int,
    body: schemas.DeliveryIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.DeliveryOut:
    _piecework(session, household.id, emp_id)
    d = session.get(DeliveryEntry, entry_id)
    if d is None or d.employment_id != emp_id:
        raise HTTPException(404, f"delivery entry {entry_id} not found")
    changed = body.model_dump(exclude_unset=True)
    employment = _get(session, household.id, emp_id)
    if employment.end_date is not None and body.work_date > employment.end_date:
        raise HTTPException(422, "work date is after the employment end date")
    if "hourly_rate" in changed:
        changed.pop("hourly_rate")
        changed["hourly_rate_pence"] = body.hourly_rate.pence if body.hourly_rate is not None else 0
    if "delivery_rate" in changed:
        changed.pop("delivery_rate")
        changed["delivery_rate_pence"] = (
            body.delivery_rate.pence if body.delivery_rate is not None else 0
        )
    changed.pop("tips", None)
    if "charges" in changed:
        changed.pop("charges")
        d.charges.clear()
        d.charges.extend(
            DeliveryCharge(amount_pence=charge.amount.pence, label=charge.label)
            for charge in body.charges
        )
    if "tips" in body.model_fields_set:
        changed["tips_pence"] = body.tips.pence if body.tips else 0
    if (
        changed.get("hours", d.hours) == 0
        and changed.get("deliveries", d.deliveries) == 0
        and not d.charges
    ):
        raise HTTPException(422, "a shift needs hours, deliveries or charges")
    old_work_date = d.work_date
    for k, v in changed.items():
        setattr(d, k, v)
    session.flush()
    if old_work_date != d.work_date:
        _sync_delivery_run(session, employment, old_work_date)
    _sync_delivery_run(session, employment, d.work_date)
    emit(
        session,
        household.id,
        actor,
        "update",
        "delivery_entry",
        d.id,
        {"employment_id": emp_id, "fields": sorted(changed)},
    )
    return schemas.DeliveryOut.model_validate(d)


@router.delete("/{emp_id}/deliveries/{entry_id}", status_code=204)
def delete_delivery(
    emp_id: int,
    entry_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> None:
    _piecework(session, household.id, emp_id)
    d = session.get(DeliveryEntry, entry_id)
    if d is None or d.employment_id != emp_id:
        raise HTTPException(404, f"delivery entry {entry_id} not found")
    if d.source_transaction_id is not None:
        raise HTTPException(409, "imported history is immutable; correct the source breakdown")
    employment = _get(session, household.id, emp_id)
    session.delete(d)
    session.flush()
    _sync_delivery_run(session, employment, d.work_date)
    emit(
        session,
        household.id,
        actor,
        "delete",
        "delivery_entry",
        entry_id,
        {"employment_id": emp_id, "work_date": str(d.work_date)},
    )


def _overtime_rows(ledger: overtime_pay.Ledger) -> dict[int, schemas.OvertimeOut]:
    result: dict[int, schemas.OvertimeOut] = {}
    batches: dict[tuple[str, date, bool], list[OvertimeEntry]] = {}

    def quote(key: str, rows: list[OvertimeEntry]) -> None:
        if key == "week_approve":
            amounts, peer_delta = ledger.preview(rows, approve=True)
        elif "rate" in key:
            rates = {r.id: target.multiplier_bps for r in rows
                     if (target := result[r.id].rate_change) is not None}
            amounts, peer_delta = ledger.preview(rows, rates=rates)
        else:
            moves = {r.id: r.work_date if r.deferred_to else result[r.id].next_month
                     for r in rows}
            amounts, peer_delta = ledger.preview(
                rows, moves={i: d for i, d in moves.items() if d is not None})
        for r in rows:
            item = result[r.id]
            if item.quotes is None:
                item.quotes = {}
            item.quotes[key] = schemas.OvertimeQuote(
                pay_pence=amounts[r.id], peer_delta_pence=peer_delta)
            if key == "rate" and item.rate_change:
                item.rate_change.pay_pence = amounts[r.id]

    for row in ledger.rows:
        data = schemas.OvertimeOut.model_validate(row)
        result[row.id] = data
        data.pay_pence = ledger.pay[row.id]
        data.revision = ledger.revision(row)
        data.normal_month, data.next_month = overtime_month.months(row.employment, row.work_date)
        data.pay_month = ledger.periods[row.id].month or overtime_month.rate_month(
            row, data.normal_month)
        target = overtime_month.rate_target(row)
        if target is not None:
            data.rate_change = schemas.OvertimeRatePreview(
                multiplier_bps=target, pay_pence=row.pay_at(target),
                pay_month=data.pay_month,
            )
        if not ledger.context:
            continue
        monday = row.work_date - timedelta(days=row.work_date.weekday())
        if row.status == OvertimeStatus.submitted:
            batches.setdefault(("week_approve", monday, False), []).append(row)
        if target is not None:
            quote("rate", [row])
            rate_key = ("week_rate", monday, row.original_multiplier_bps is not None)
            batches.setdefault(rate_key, []).append(row)
        if data.normal_month and (row.deferred_to or
                (data.next_month and row.status != OvertimeStatus.rejected)):
            quote("month", [row])
            batches.setdefault(("week_month", monday, row.deferred_to is not None), []).append(row)
    for (key, _, _), rows in batches.items():
        quote(key, rows)
    return result


@router.post("/{emp_id}/overtime-rate")
def adjust_overtime_rate(
    emp_id: int, body: schemas.OvertimeRateIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
) -> list[schemas.OvertimeOut]:
    employer = _get(session, household.id, emp_id)
    with session.begin_nested():
        ot.lock_entries(session, emp_id)
        session.refresh(employer)
        before = overtime_pay.Ledger(session, employer).pay
        changes = overtime_month.adjust_rate(
            session, employer, revisions={item.id: item.revision for item in body.entries},
            week_start=body.week_start, payday_rule=body.payday_rule, undo=body.undo,
        )
        after = _overtime_rows(overtime_pay.Ledger(session, employer))
        for row, previous in changes:
            emit(
                session, household.id, actor,
                "restore_overtime_rate" if body.undo else "double_time",
                "overtime_entry", row.id,
                {"employment_id": emp_id, "previous_multiplier_bps": previous,
                 "multiplier_bps": row.multiplier_bps,
                 "previous_pay_pence": before[row.id], "pay_pence": after[row.id].pay_pence},
            )
        return [after[row.id] for row, _ in changes]


@router.post("/{emp_id}/overtime-pay-month")
def move_overtime(
    emp_id: int, body: schemas.OvertimeMoveIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
) -> list[schemas.OvertimeOut]:
    employer = _get(session, household.id, emp_id)
    with session.begin_nested():
        moved = overtime_month.move(
            session, employer, revisions={item.id: item.revision for item in body.entries},
            week_start=body.week_start, payday_rule=body.payday_rule, undo=body.undo,
        )
        for row in moved:
            emit(
                session, household.id, actor,
                "restore_pay_month" if body.undo else "defer_pay_month",
                "overtime_entry", row.id,
                {"employment_id": emp_id,
                 "deferred_to": str(row.deferred_to) if row.deferred_to else None},
            )
        after = _overtime_rows(overtime_pay.Ledger(session, employer))
        return [after[row.id] for row in moved]


@router.get("/{emp_id}/overtime-entries", response_model=list[schemas.OvertimeOut])
def list_overtime(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
    status: OvertimeStatus | None = None,
) -> list[schemas.OvertimeOut]:
    e = _get(session, household.id, emp_id)
    rows = _overtime_rows(overtime_pay.Ledger(session, e))
    return [r for r in rows.values() if status is None or r.status == status]


@router.post("/{emp_id}/overtime-entries", response_model=schemas.OvertimeOut, status_code=201)
def create_overtime(
    emp_id: int,
    body: schemas.OvertimeIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.OvertimeOut:
    e = _get(session, household.id, emp_id)
    o = ot.create_entry(
        session,
        e,
        work_date=body.work_date,
        hours=body.hours,
        multiplier_bps=body.multiplier_bps,
        day_type=body.day_type,
        notes=body.notes,
    )
    session.refresh(o)  # Return the same Numeric representation and revision as subsequent GETs.
    emit(
        session,
        household.id,
        actor,
        "create",
        "overtime_entry",
        o.id,
        {
            "employment_id": e.id,
            "work_date": str(o.work_date),
            "day_type": o.day_type.value,
            "hours": str(o.hours),
        },
    )
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    return _overtime_rows(overtime_pay.Ledger(session, o.employment))[o.id]


@router.post(
    "/{emp_id}/overtime-weeks/{week_start}/{action}", response_model=schemas.OvertimeWeekOut
)
def overtime_week_transition(
    emp_id: int,
    week_start: date,
    action: Literal["submit", "approve", "reject"],
    body: schemas.OvertimeWeekIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.OvertimeWeekOut:
    _get(session, household.id, emp_id)
    if week_start.weekday() != 0:
        raise HTTPException(422, "week_start must be a Monday")
    try:
        week_end = week_start + timedelta(days=6)
    except OverflowError as error:
        raise HTTPException(422, "week extends beyond the supported date range") from error
    with session.begin_nested():
        entries = ot.transition_week(
            session,
            emp_id,
            week_start,
            action,
            {entry.id: entry.revision for entry in body.entries},
        )
        for entry in entries:
            emit(
                session,
                household.id,
                actor,
                action,
                "overtime_entry",
                entry.id,
                {
                    "employment_id": emp_id,
                    "status": entry.status.value,
                    "week_start": str(week_start),
                    "week_end": str(week_end),
                },
            )
        session.flush()
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    return schemas.OvertimeWeekOut(
        week_start=week_start, week_end=week_end, action=action, updated_count=len(entries)
    )


@router.post("/{emp_id}/overtime-entries/{entry_id}/{action}", response_model=schemas.OvertimeOut)
def overtime_transition(
    emp_id: int,
    entry_id: int,
    action: str,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.OvertimeOut:
    e = _get(session, household.id, emp_id)
    ot.lock_entries(session, emp_id)
    session.refresh(e)
    o = _entry(session, emp_id, entry_id)
    handlers = {
        "submit": ot.submit,
        "approve": ot.approve,
        "reject": ot.reject,
        "rework": ot.rework,
    }
    if action not in handlers:
        raise HTTPException(404, f"unknown action {action!r}")
    handlers[action](o)
    session.flush()
    emit(
        session,
        household.id,
        actor,
        action,
        "overtime_entry",
        o.id,
        {"employment_id": emp_id, "status": o.status.value},
    )
    payroll_automation.refresh(session, e)
    return _overtime_rows(overtime_pay.Ledger(session, o.employment))[o.id]


@router.patch("/{emp_id}/overtime-entries/{entry_id}", response_model=schemas.OvertimeOut)
def patch_overtime(
    emp_id: int,
    entry_id: int,
    body: schemas.OvertimePatch,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.OvertimeOut:
    e = _get(session, household.id, emp_id)
    ot.lock_entries(session, emp_id)
    session.refresh(e)
    o = _entry(session, emp_id, entry_id)
    changed = body.model_dump(exclude_unset=True)
    ot.update_entry(
        session,
        o,
        e,
        work_date=changed.get("work_date"),
        hours=changed.get("hours"),
        multiplier_bps=changed.get("multiplier_bps"),
        day_type=changed.get("day_type"),
        notes=changed.get("notes", ...),
    )
    session.refresh(o)
    emit(
        session,
        household.id,
        actor,
        "update",
        "overtime_entry",
        o.id,
        {"employment_id": emp_id, "fields": sorted(changed.keys())},
    )
    payroll_automation.refresh(session, e)
    return _overtime_rows(overtime_pay.Ledger(session, o.employment))[o.id]


@router.delete("/{emp_id}/overtime-entries/{entry_id}", status_code=204)
def delete_overtime(
    emp_id: int,
    entry_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> None:
    e = _get(session, household.id, emp_id)
    ot.lock_entries(session, emp_id)
    session.refresh(e)
    o = _entry(session, emp_id, entry_id)
    ot.delete_entry(session, o)
    payroll_automation.refresh(session, e)
    emit(
        session,
        household.id,
        actor,
        "delete",
        "overtime_entry",
        entry_id,
        {"employment_id": emp_id, "work_date": str(o.work_date)},
    )


def _run(session: Session, emp_id: int, run_id: int) -> PayrollRun:
    r = session.get(PayrollRun, run_id)
    if r is None or r.employment_id != emp_id:
        raise HTTPException(404, f"payroll run {run_id} not found")
    return r


@router.get("/{emp_id}/payroll-runs", response_model=list[schemas.PayrollRunOut])
def list_payroll_runs(
    emp_id: int,
    household: HouseholdDep,
    session: SessionDep,
) -> list[schemas.PayrollRunOut]:
    e = _get(session, household.id, emp_id)
    return [
        schemas.PayrollRunOut.model_validate(r) for r in payrun.runs_for_employment(session, e.id)
    ]


@router.post("/{emp_id}/payroll-runs", response_model=schemas.PayrollRunOut, status_code=201)
def create_payroll_run(
    emp_id: int,
    body: schemas.PayrollRunIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.PayrollRunOut:
    e = _get(session, household.id, emp_id)
    r = payrun.generate(
        session,
        e,
        start=body.period_start,
        end=body.period_end,
        pay_date=body.pay_date,
        bonus_pence=body.bonus.pence if body.bonus else 0,
        allowance_pence=body.allowance.pence if body.allowance else 0,
        unpaid_leave_pence=body.unpaid_leave.pence if body.unpaid_leave else 0,
        unpaid_leave_days=body.unpaid_leave_days,
    )
    schedule.rematerialize_payroll_run(session, r)
    payroll_automation.refresh(session, e)
    emit(
        session,
        household.id,
        actor,
        "create",
        "payroll_run",
        r.id,
        {"employment_id": e.id, "period_end": str(r.period_end), "status": r.status.value},
    )
    return schemas.PayrollRunOut.model_validate(r)


@router.get("/{emp_id}/payroll-runs/{run_id}", response_model=schemas.PayrollRunOut)
def get_payroll_run(
    emp_id: int,
    run_id: int,
    household: HouseholdDep,
    session: SessionDep,
) -> schemas.PayrollRunOut:
    _get(session, household.id, emp_id)
    return schemas.PayrollRunOut.model_validate(_run(session, emp_id, run_id))


@router.post("/{emp_id}/payroll-runs/{run_id}/verify-inputs",
             response_model=schemas.PayrollVerifyInputsOut)
def verify_payroll_inputs(
    emp_id: int,
    run_id: int,
    body: schemas.PayrollVerifyInputsIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
    profile: ProfileDep,
) -> schemas.PayrollVerifyInputsOut:
    employment = _get(session, household.id, emp_id)
    if profile is None or profile.id != employment.profile_id:
        raise HTTPException(403, "only the identified payroll owner may verify inputs")
    _run(session, emp_id, run_id)
    run, refresh = payroll_evidence.verify_inputs(
        session, employment, run_id,
        actor=f"profile:{profile.id}" if actor == "anonymous" else actor,
        **body.model_dump(),
    )
    return schemas.PayrollVerifyInputsOut(
        run=schemas.PayrollRunOut.model_validate(run),
        refresh=schemas.PayrollRefreshOut.model_validate(refresh),
    )


@router.post("/{emp_id}/payroll-runs/{run_id}/reconcile", response_model=schemas.PayrollRunOut)
def reconcile_payroll_run(
    emp_id: int,
    run_id: int,
    body: schemas.PayrollReconcileIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.PayrollRunOut:
    _get(session, household.id, emp_id)
    r = _run(session, emp_id, run_id)
    variances = payrun.reconcile(session, r, **body.model_dump())
    schedule.rematerialize_payroll_run(session, r)  # → scheduled
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    emit(
        session,
        household.id,
        actor,
        "reconcile",
        "payroll_run",
        r.id,
        {
            "employment_id": emp_id,
            "variance_kinds": [v.kind.value for v in variances],
            "variance_count": len(variances),
        },
    )
    return schemas.PayrollRunOut.model_validate(r)


@router.post("/{emp_id}/rebuild-forecasts")
def rebuild_payroll_forecasts(
    emp_id: int,
    body: schemas.PayrollRebuildIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> dict[str, object]:
    employment = _get(session, household.id, emp_id)
    result = payrun.rebuild_forecasts(session, employment, **body.model_dump())
    if body.apply:
        emit(
            session,
            household.id,
            actor,
            "rebuild",
            "employment",
            emp_id,
            {"run_ids": [c["run_id"] for c in result["changes"]]},
        )
    return result


@router.post(
    "/{emp_id}/payroll-runs/{run_id}/correct", response_model=schemas.PayrollRunOut, status_code=201
)
def correct_payroll_run(
    emp_id: int,
    run_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.PayrollRunOut:
    _get(session, household.id, emp_id)
    r = _run(session, emp_id, run_id)
    new = payrun.correct(session, r)
    schedule.rematerialize_payroll_run(session, r)  # drop corrected
    schedule.rematerialize_payroll_run(session, new)  # add correction
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    emit(
        session,
        household.id,
        actor,
        "correct",
        "payroll_run",
        r.id,
        {"employment_id": emp_id, "corrected_by": new.id},
    )
    return schemas.PayrollRunOut.model_validate(new)


@router.post("/{emp_id}/payroll-runs/{run_id}/reopen", response_model=schemas.PayrollRunOut)
def reopen_payroll_run(
    emp_id: int,
    run_id: int,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.PayrollRunOut:
    """Re-open a reconciled run so a manual override can be applied
    (issue #85) — audited; actuals are preserved."""
    _get(session, household.id, emp_id)
    r = _run(session, emp_id, run_id)
    new = payrun.reopen(session, r)
    schedule.rematerialize_payroll_run(session, r)
    schedule.rematerialize_payroll_run(session, new)
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    emit(
        session,
        household.id,
        actor,
        "reopen",
        "payroll_run",
        r.id,
        {"employment_id": emp_id, "status": r.status.value},
    )
    return schemas.PayrollRunOut.model_validate(new)


@router.post(
    "/{emp_id}/payroll-runs/{run_id}/overrides",
    response_model=schemas.PayrollOverrideOut,
    status_code=201,
)
def override_payroll_run(
    emp_id: int,
    run_id: int,
    body: schemas.PayrollOverrideIn,
    household: HouseholdDep,
    session: SessionDep,
    actor: ActorDep,
) -> schemas.PayrollOverrideOut:
    """Run-scoped manual adjustment with mandatory reason (issue #85).
    Visible as a distinct component line; never carried forward."""
    _get(session, household.id, emp_id)
    r = _run(session, emp_id, run_id)
    ov = payrun.apply_override(
        session,
        r,
        kind=body.kind,
        delta_pence=body.delta.pence,
        reason=body.reason,
        actor=actor or "unknown",
    )
    schedule.rematerialize_payroll_run(session, r)
    payroll_automation.refresh(session, _get(session, household.id, emp_id))
    emit(
        session,
        household.id,
        actor,
        "override",
        "payroll_run",
        r.id,
        {"employment_id": emp_id, "kind": ov.kind.value, "reason": ov.reason},
    )
    return schemas.PayrollOverrideOut.model_validate(ov)
