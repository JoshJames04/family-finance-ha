"""Issue #76 — what-if scenario layer.

A scenario is a set of ops (add / remove / shift) applied to a COPY
of the expected-movement stream — real ``ExpectedMovement`` rows are
never read for write and never modified. ``run()`` projects the same
account twice over the same window and diffs the two series, so the
answer is deterministic: same rows + same ops → identical diff.

Payday anchors come from the BASELINE stream: removing a payroll
movement in a scenario must not silently redefine "payday" and hide
the effect it was meant to show.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import scenario_changes as changes
from app.domain.accounts import current_balance
from app.domain.projection import (
    MAX_HORIZON_DAYS,
    Projection,
    _aggregate,
    _assemble,
    _ledger_movements,
    _movement_rows,
    _next_payday,
    _payday_dates,
)
from app.persistence.models import (
    Account,
    Employment,
    ExpectedMovement,
    ExpectedSource,
    Scenario,
    ScenarioOp,
    ScenarioOpKind,
    TransferRule,
)


class ScenarioError(ValueError):
    """Domain rejection → 422 at the API edge."""


@dataclass(frozen=True)
class PaydayDelta:
    date: date
    baseline_balance_pence: int
    scenario_balance_pence: int
    delta_pence: int


@dataclass(frozen=True)
class ScenarioDiff:
    """Where the scenario changed the story vs baseline."""
    min_balance_changed: bool
    baseline_min_balance_pence: int
    baseline_min_balance_date: date | None
    scenario_min_balance_pence: int
    scenario_min_balance_date: date | None
    min_balance_delta_pence: int
    safe_to_spend_delta_pence: int
    paydays: list[PaydayDelta]


@dataclass(frozen=True)
class ScenarioRun:
    scenario_id: int
    account_id: int
    days: int
    baseline: Projection
    projection: Projection
    diff: ScenarioDiff


def create_scenario(session: Session, household_id: int,
                    name: str) -> Scenario:
    s = Scenario(household_id=household_id, name=name)
    session.add(s)
    session.flush()
    return s


def list_scenarios(session: Session, household_id: int
                   ) -> list[Scenario]:
    return list(session.scalars(
        select(Scenario).where(Scenario.household_id == household_id)
        .order_by(Scenario.name)))


def get_scenario(session: Session, household_id: int,
                 scenario_id: int) -> Scenario | None:
    return session.scalar(
        select(Scenario).where(Scenario.id == scenario_id,
                               Scenario.household_id == household_id))


def delete_scenario(session: Session, scenario: Scenario) -> None:
    session.delete(scenario)


def add_op(session: Session, scenario: Scenario, *,
           kind: ScenarioOpKind,
           expected_movement_id: int | None = None,
           account_id: int | None = None,
           expected_date: date | None = None,
           amount_pence: int | None = None,
           label: str | None = None,
           options: changes.Change | None = None,
           replace: ScenarioOp | None = None) -> ScenarioOp:
    """Validate kind-specific payloads, then persist. ``remove`` /
    ``shift`` must point at a real movement in the same household —
    enforced once at write time so ``run()`` can treat references as
    degrade-to-no-op (movements are re-materialised)."""
    if options:
        if kind is not ScenarioOpKind.add or not expected_date:
            raise ScenarioError("Select a start date for the change")
        if options.until and options.until < expected_date:
            raise ScenarioError("End date precedes the first payment")
        if not isinstance(options, changes.Repeat):
            amount_pence = None
            for other in scenario.ops:
                if other is replace or not other.options or not other.expected_date:
                    continue
                old = changes.details(other)
                same = (
                    isinstance(options, changes.Salary) and isinstance(old, changes.Salary)
                    and options.employer_id == old.employer_id
                ) or (
                    isinstance(options, changes.Funding) and isinstance(old, changes.Funding)
                    and options.rule_id == old.rule_id
                )
                if (same and expected_date <= (old.until or date.max)
                        and other.expected_date <= (options.until or date.max)):
                    raise ScenarioError("Overlapping changes to the same schedule")
        elif not amount_pence:
            raise ScenarioError("Enter a non-zero amount")
    if kind is ScenarioOpKind.add:
        missing = [f for f, v in (
            ("account_id", account_id), ("expected_date", expected_date),
            ("amount_pence", amount_pence), ("label", label))
            if v is None and not (f == "amount_pence" and options)]
        if missing:
            raise ScenarioError(
                f"add op requires {', '.join(missing)}")
    else:
        if expected_movement_id is None:
            raise ScenarioError(f"{kind} op requires expected_movement_id")
        exists = session.scalar(
            select(ExpectedMovement.id).where(
                ExpectedMovement.id == expected_movement_id,
                ExpectedMovement.household_id == scenario.household_id))
        if exists is None:
            raise ScenarioError(
                f"expected_movement {expected_movement_id} not found")
        if kind is ScenarioOpKind.shift and expected_date is None:
            raise ScenarioError("shift op requires expected_date")
    op = replace if replace is not None else ScenarioOp(scenario_id=scenario.id)
    op.kind = kind
    op.options = options.model_dump(mode="json") if options else None
    op.expected_movement_id = expected_movement_id if kind != ScenarioOpKind.add else None
    op.account_id = account_id
    op.expected_date = expected_date
    op.amount_pence = amount_pence
    op.label = label
    session.add(op)
    session.flush()
    session.expire(scenario, ["ops"])
    return op


def _apply_ops(rows: list[tuple[int, date, int]],
               ops: list[ScenarioOp], account_id: int,
               start: date, end: date) -> list[tuple[date, int]]:
    """Fold ops onto a copied row stream; real rows untouched.

    Ops are ordered by creation so add→remove→shift compose in the
    sequence the user defined them."""
    removed = {o.expected_movement_id for o in ops
               if o.kind is ScenarioOpKind.remove}
    shifted = {o.expected_movement_id: o.expected_date for o in ops
               if o.kind is ScenarioOpKind.shift}
    out: list[tuple[date, int]] = []
    for mid, d, amt in rows:
        if mid in removed:
            continue
        new_date = shifted.get(mid, d)
        out.append((new_date if new_date is not None else d, amt))
    for o in ops:
        if (o.kind is ScenarioOpKind.add
                and o.account_id == account_id):
            assert o.expected_date is not None
            if o.options:
                setting = changes.details(o)
                if isinstance(setting, changes.Repeat):
                    assert o.amount_pence is not None
                    for day in setting.dates(o.expected_date, start, end):
                        out.append((day, o.amount_pence))
            else:
                assert o.amount_pence is not None
                out.append((o.expected_date, o.amount_pence))
    # Shifts can push a movement outside the window — clip so
    # out-of-window items affect neither the series nor committed.
    return [(d, a) for d, a in out if start < d <= end]


def _balances_by_date(proj: Projection) -> dict[date, int]:
    return {p.date: p.balance_pence for p in proj.days}


def run(session: Session, scenario: Scenario, account: Account,
        days: int, from_date: date | None = None) -> ScenarioRun:
    """Baseline vs scenario projection over the same window."""
    days = max(1, min(days, MAX_HORIZON_DAYS))
    today = from_date or date.today()
    end = today + timedelta(days=days)

    ops: list[ScenarioOp] = []
    overdue: dict[int, dict[int, tuple[ExpectedMovement, ExpectedMovement]]] = {}
    # Keep both legs adjacent in creation order. A later change on either
    # side must supersede the same shift on both accounts.
    for change in sorted(scenario.ops, key=lambda op: op.id):
        if not change.expected_movement_id:
            ops.append(change)
            continue
        source = session.get(ExpectedMovement, change.expected_movement_id)
        if not source or source.household_id != scenario.household_id:
            continue
        if source.source_type != ExpectedSource.transfer_rule:
            ops.append(change)
            continue
        rule = session.get(TransferRule, source.source_id)
        if not rule or rule.household_id != scenario.household_id or not rule.active:
            continue
        paired = changes.funding_rows(session, rule, source.expected_date - timedelta(days=1),
                                     source.expected_date)
        if not paired or source not in paired[0]:
            # Settled, dismissed and incomplete transfers drop out together.
            continue
        ops.append(change)
        debit, credit = paired[0]
        if source.expected_date <= today and change.kind is ScenarioOpKind.shift:
            overdue.setdefault(rule.id, {})[debit.id] = (debit, credit)
        ops.append(ScenarioOp(kind=change.kind, expected_date=change.expected_date,
                              expected_movement_id=credit.id if source == debit else debit.id))
    shifted_ids = tuple(
                        op.expected_movement_id for op in ops
                        if op.kind is ScenarioOpKind.shift and op.expected_movement_id is not None
                        and op.expected_date is not None and today < op.expected_date <= end)
    rows = _movement_rows(session, account.id, today, end, include_ids=shifted_ids,
                          include_zero=True)
    base_rows = [(d, amt) for _, d, amt in rows if today < d <= end]
    adjusted_end = max([end, *(day for _, day, _ in rows)])
    replacements: dict[int, int] = {}
    zero_shares: list[tuple[date, int]] = []
    salaries: dict[int, list[ScenarioOp]] = {}
    for op in ops:
        if not op.options:
            continue
        setting = changes.details(op)
        if isinstance(setting, changes.Salary) and op.account_id == account.id:
            salaries.setdefault(setting.employer_id, []).append(op)
        elif isinstance(setting, changes.Funding):
            rule = session.get(TransferRule, setting.rule_id)
            if not rule or rule.household_id != scenario.household_id or not rule.active:
                raise ScenarioError("Transfer schedule unavailable")
            if account.id not in (rule.source_account_id, rule.dest_account_id):
                continue
            pairs = changes.funding_rows(session, rule, today, adjusted_end)
            pairs.extend(overdue.get(rule.id, {}).values())
            for debit, credit in pairs:
                if changes.active(op, debit.expected_date):
                    if debit.id is None:
                        sign = -1 if debit.account_id == account.id else 1
                        if debit.expected_date <= end:
                            zero_shares.append((debit.expected_date, sign * setting.pence))
                        continue
                    replacements[debit.id] = -setting.pence
                    replacements[credit.id] = setting.pence
    for employer_id, group in salaries.items():
        emp = session.get(Employment, employer_id)
        if not emp or emp.household_id != scenario.household_id or (
                emp.paid_into_account_id != account.id):
            raise ScenarioError("Check the salary receiving account")
        for movement, net in changes.salary_rows(
                session, emp, group, today, adjusted_end, shifted_ids=shifted_ids):
            replacements[movement.id] = net
    adjusted = [(mid, day, replacements.get(mid, amount)) for mid, day, amount in rows]
    scen_rows = _apply_ops(adjusted, ops, account.id,
                           today, end)

    scen_rows.extend(zero_shares)
    postings = _ledger_movements(session, account.id, today, end)
    balance = current_balance(session, account.id, through=today)
    payday = _next_payday(session, account.id, today, end)

    base_net, base_neg = _aggregate(postings + base_rows)
    scen_net, scen_neg = _aggregate(postings + scen_rows)
    baseline = _assemble(account, balance, base_net, base_neg,
                         payday, today, end)
    projected = _assemble(account, balance, scen_net, scen_neg,
                          payday, today, end)

    base_bal = _balances_by_date(baseline)
    scen_bal = _balances_by_date(projected)
    paydays = [
        PaydayDelta(d, base_bal[d], scen_bal[d],
                    scen_bal[d] - base_bal[d])
        for d in _payday_dates(session, account.id, today, end)]
    diff = ScenarioDiff(
        min_balance_changed=(
            baseline.min_balance_date != projected.min_balance_date
            or baseline.min_balance_pence != projected.min_balance_pence),
        baseline_min_balance_pence=baseline.min_balance_pence,
        baseline_min_balance_date=baseline.min_balance_date,
        scenario_min_balance_pence=projected.min_balance_pence,
        scenario_min_balance_date=projected.min_balance_date,
        min_balance_delta_pence=(
            projected.min_balance_pence - baseline.min_balance_pence),
        safe_to_spend_delta_pence=(
            projected.safe_to_spend_pence - baseline.safe_to_spend_pence),
        paydays=paydays)
    return ScenarioRun(scenario.id, account.id, days,
                       baseline, projected, diff)
