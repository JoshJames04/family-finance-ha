"""What-if scenarios (issue #76): saveable op layers that replay the
projection against an adjusted movement stream. Sandbox ops never
touch real ExpectedMovement rows."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api import schemas
from app.api.audit import emit
from app.api.deps import ActorDep, HouseholdDep, ProfileDep, SessionDep
from app.api.v1.accounts import projection_out
from app.domain import rbac
from app.domain import scenario as scen
from app.domain import scenario_changes as changes
from app.persistence.models import (
    Employment,
    ExpectedMovement,
    ExpectedSource,
    Scenario,
    ScenarioOp,
    ScenarioOpKind,
    TransferRule,
    UserProfile,
)

router = APIRouter(prefix="/scenarios", tags=["scenarios"])


def _get(
    session: Session, household_id: int, scenario_id: int
) -> Scenario:
    s = scen.get_scenario(session, household_id, scenario_id)
    if s is None:
        raise HTTPException(404, f"scenario {scenario_id} not found")
    return s


def _scope(session: Session, hid: int, profile: UserProfile | None,
           aid: int | None, mid: int | None, option: changes.Change | None,
           *, creating: bool = False) -> None:
    from app.api.v1.accounts import _get as get_account
    accounts: set[int | None] = {aid} if aid is not None else set()
    if mid is not None:
        m = session.get(ExpectedMovement, mid)
        if not m or m.household_id != hid:
            if creating:
                raise HTTPException(422, "Scheduled movement unavailable")
        else:
            accounts.add(m.account_id)
            if m.source_type == ExpectedSource.transfer_rule:
                transfer = session.get(TransferRule, m.source_id)
                if transfer and transfer.household_id == hid:
                    accounts.update([transfer.source_account_id, transfer.dest_account_id])
    if isinstance(option, changes.Salary):
        emp = session.get(Employment, option.employer_id)
        if emp is None:
            if creating or aid is None:
                raise HTTPException(404, "Employer unavailable")
        else:
            if emp.household_id != hid or not rbac.visible(emp.profile_id, profile):
                raise HTTPException(404, "Employer unavailable")
            if creating and (emp.employment_type == "piecework" or not aid
                             or emp.paid_into_account_id != aid or not emp.payday_rule):
                raise HTTPException(422, "Set a salaried job, payday and receiving account first")
    if isinstance(option, changes.Funding):
        rule = session.get(TransferRule, option.rule_id)
        # An old layer can outlive its transfer. Keep checking the saved
        # account so its owner can remove it without authorising a new one.
        if rule is None:
            if creating or aid is None:
                raise HTTPException(404, "Transfer unavailable")
        else:
            if rule.household_id != hid:
                raise HTTPException(404, "Transfer unavailable")
            if creating and (not rule.active or aid != rule.source_account_id):
                raise HTTPException(422, "Select an active transfer and its source")
            accounts.update([rule.source_account_id, rule.dest_account_id])
    for account_id in accounts:
        if (account_id is not None and get_account(session, hid, account_id, profile).archived
                and creating):
            raise HTTPException(422, "Choose an active account")


def _check_layer(session: Session, scenario: Scenario, profile: UserProfile | None) -> None:
    for op in scenario.ops:
        _scope(session, scenario.household_id, profile, op.account_id, op.expected_movement_id,
               changes.details(op) if op.options else None)


class Preview(BaseModel):
    dates: list[date]
    total_pence: int
    count: int
    first_before: int | None = None
    first_after: int | None = None


@router.post("/{scenario_id}/preview")
def preview(
    scenario_id: int, body: schemas.ScenarioOpIn, household: HouseholdDep,
    session: SessionDep, profile: ProfileDep,
    days: Annotated[int, Query(ge=1, le=731)] = 90,
) -> Preview:
    _get(session, household.id, scenario_id)
    option, first = body.options, body.expected_date
    _scope(session, household.id, profile, body.account_id,
           body.expected_movement_id, option, creating=True)
    if not first or not option or (option.until and option.until < first):
        raise HTTPException(422, "Check start and end dates")
    start = date.today()
    end = start + timedelta(days=days)
    if isinstance(option, changes.Repeat):
        dates = list(option.dates(first, start, end))
        return Preview(dates=dates[:4], count=len(dates),
                       total_pence=len(dates) * (body.amount.pence if body.amount else 0))
    candidate = ScenarioOp(expected_date=first, options=option.model_dump(mode="json"))
    if isinstance(option, changes.Funding):
        rule = session.get(TransferRule, option.rule_id)
        assert rule
        pairs = [(m, -option.pence) for m, _ in changes.funding_rows(session, rule, start, end)
                 if changes.active(candidate, m.expected_date)]
    else:
        emp = session.get(Employment, option.employer_id)
        assert emp
        try:
            pairs = changes.salary_rows(session, emp, [candidate], start, end)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if not pairs:
        raise HTTPException(422, "No eligible forecasts. Check the dates, schedule and horizon.")
    return Preview(dates=[m.expected_date for m, _ in pairs[:4]], count=len(pairs),
                   total_pence=sum(net - m.amount_pence for m, net in pairs),
                   first_before=pairs[0][0].amount_pence, first_after=pairs[0][1])


@router.put("/{scenario_id}/ops/{op_id}", response_model=schemas.ScenarioOpOut)
def edit_op(
    scenario_id: int, op_id: int, body: schemas.ScenarioOpIn,
    household: HouseholdDep, session: SessionDep, actor: ActorDep, profile: ProfileDep,
) -> schemas.ScenarioOpOut:
    return _save(scenario_id, body, household, session, actor, profile, op_id)


@router.get("", response_model=list[schemas.ScenarioOut])
def list_scenarios(
    household: HouseholdDep, session: SessionDep,
) -> list[schemas.ScenarioOut]:
    return [schemas.ScenarioOut.model_validate(s)
            for s in scen.list_scenarios(session, household.id)]


@router.post("", response_model=schemas.ScenarioOut, status_code=201)
def create_scenario(
    body: schemas.ScenarioIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
) -> schemas.ScenarioOut:
    s = scen.create_scenario(session, household.id, body.name)
    emit(session, household.id, actor, "create", "scenario", s.id,
         {"name": body.name})
    return schemas.ScenarioOut.model_validate(s)


@router.delete("/{scenario_id}", status_code=204)
def delete_scenario(
    scenario_id: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, profile: ProfileDep,
) -> None:
    s = _get(session, household.id, scenario_id)
    _check_layer(session, s, profile)
    emit(session, household.id, actor, "delete", "scenario", s.id)
    scen.delete_scenario(session, s)


@router.get("/{scenario_id}/ops",
            response_model=list[schemas.ScenarioOpOut])
def list_ops(
    scenario_id: int, household: HouseholdDep, session: SessionDep,
    profile: ProfileDep,
) -> list[schemas.ScenarioOpOut]:
    s = _get(session, household.id, scenario_id)
    _check_layer(session, s, profile)
    return [schemas.ScenarioOpOut.model_validate(o) for o in s.ops]


@router.delete("/{scenario_id}/ops/{op_id}", status_code=204)
def delete_op(
    scenario_id: int, op_id: int, household: HouseholdDep,
    session: SessionDep, actor: ActorDep, profile: ProfileDep,
) -> None:
    s = _get(session, household.id, scenario_id)
    _check_layer(session, s, profile)
    op = next((o for o in s.ops if o.id == op_id), None)
    if op is None:
        raise HTTPException(404, f"op {op_id} not found")
    emit(session, household.id, actor, "delete_op", "scenario", s.id,
         {"op_id": op_id, "kind": op.kind.value})
    session.delete(op)


@router.post("/{scenario_id}/ops",
             response_model=schemas.ScenarioOpOut, status_code=201)
def add_op(
    scenario_id: int, body: schemas.ScenarioOpIn,
    household: HouseholdDep, session: SessionDep, actor: ActorDep, profile: ProfileDep,
) -> schemas.ScenarioOpOut:
    return _save(scenario_id, body, household, session, actor, profile)


def _save(
    scenario_id: int, body: schemas.ScenarioOpIn, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, profile: ProfileDep, op_id: int | None = None,
) -> schemas.ScenarioOpOut:
    s = _get(session, household.id, scenario_id)
    _check_layer(session, s, profile)
    _scope(session, household.id, profile, body.account_id, body.expected_movement_id,
           body.options, creating=True)
    existing = next((o for o in s.ops if o.id == op_id), None)
    if op_id is not None and not existing:
        raise HTTPException(404, "Change unavailable")
    if isinstance(body.options, (changes.Salary, changes.Funding)):
        preview(scenario_id, body, household, session, profile, 731)
    try:
        op = scen.add_op(
            session, s, kind=ScenarioOpKind(body.kind),
            expected_movement_id=body.expected_movement_id,
            account_id=body.account_id,
            expected_date=body.expected_date,
            amount_pence=(body.amount.pence
                          if body.amount is not None else None),
            label=body.label, options=body.options, replace=existing)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    emit(session, household.id, actor, "edit_op" if existing else "add_op", "scenario", s.id,
         {"op_id": op.id, "kind": body.kind})
    return schemas.ScenarioOpOut.model_validate(op)


@router.get("/{scenario_id}/run",
            response_model=schemas.ScenarioRunOut)
def run_scenario(
    scenario_id: int, household: HouseholdDep, session: SessionDep,
    profile: ProfileDep,
    account_id: Annotated[int, Query()],
    days: Annotated[int, Query(ge=1, le=731)] = 90,
) -> schemas.ScenarioRunOut:
    """Baseline vs scenario projection + structured diff."""
    from app.api.v1.accounts import _get as get_account
    s = _get(session, household.id, scenario_id)
    _check_layer(session, s, profile)
    a = get_account(session, household.id, account_id, profile)
    try:
        r = scen.run(session, s, a, days)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    d = r.diff
    return schemas.ScenarioRunOut(
        scenario_id=r.scenario_id, account_id=r.account_id,
        days=r.days,
        baseline=projection_out(r.baseline),
        projection=projection_out(r.projection),
        diff=schemas.ScenarioDiffOut(
            min_balance_changed=d.min_balance_changed,
            baseline_min_balance_pence=d.baseline_min_balance_pence,
            baseline_min_balance_date=d.baseline_min_balance_date,
            scenario_min_balance_pence=d.scenario_min_balance_pence,
            scenario_min_balance_date=d.scenario_min_balance_date,
            min_balance_delta_pence=d.min_balance_delta_pence,
            safe_to_spend_delta_pence=d.safe_to_spend_delta_pence,
            paydays=[schemas.PaydayDeltaOut(
                date=p.date,
                baseline_balance_pence=p.baseline_balance_pence,
                scenario_balance_pence=p.scenario_balance_pence,
                delta_pence=p.delta_pence) for p in d.paydays],
        ))
