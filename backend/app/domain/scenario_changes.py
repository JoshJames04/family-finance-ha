"""Bounded, read-only what-if series and payroll comparisons."""

from __future__ import annotations

import calendar
import json
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import payrun, transfer_rules
from app.domain.payroll_rebuild import _forecast_calendar, protected_run_ids
from app.domain.projection import _movement_rows
from app.persistence.models import (
    Employment,
    ExpectedMovement,
    ExpectedSource,
    PayrollComponentKind,
    PayrollRun,
    ScenarioOp,
    TransferRule,
)


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: date | None = None


class Repeat(Window):
    type: Literal["repeat"]
    unit: Literal["weeks", "months"]
    interval: int = Field(ge=1, le=520)
    count: int | None = Field(None, ge=1, le=10000)
    month_end: bool = False

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if self.until and self.count:
            raise ValueError("Select one end condition")
        if self.unit == "weeks" and self.month_end:
            raise ValueError("Month end requires a monthly interval")
        return self

    def dates(self, first: date, start: date, end: date) -> Iterator[date]:
        stop = min(end, self.until or end)
        if first > stop:
            return
        # Iterate the forecast window only. Count from the original anchor,
        # including expired payments, so February never shifts later payments.
        for offset in range(1, (stop - start).days + 1):
            day = start + timedelta(days=offset)
            if day < first:
                continue
            if self.unit == "weeks":
                index, remainder = divmod((day - first).days, 7 * self.interval)
            else:
                last = calendar.monthrange(day.year, day.month)[1]
                if day.day != (last if self.month_end else min(first.day, last)):
                    continue
                months = (day.year - first.year) * 12 + day.month - first.month
                index, remainder = divmod(months, self.interval)
            if not remainder and (self.count is None or index < self.count):
                yield day


class Salary(Window):
    type: Literal["salary"]
    employer_id: int = Field(gt=0)
    mode: Literal["percent", "delta", "replace"]
    value: int = Field(ge=-(10**11), le=10**11, strict=True)  # basis points or pence

    def adjusted(self, annual: int) -> int:
        if self.mode == "percent":
            if not -10000 <= self.value <= 1000000:
                raise ValueError("Salary percentage outside the supported range")
            return (annual * (10000 + self.value) + 5000) // 10000
        result = annual + self.value if self.mode == "delta" else self.value
        if result < 0:
            raise ValueError("Annual salary cannot be negative")
        return result


class Funding(Window):
    type: Literal["funding"]
    rule_id: int = Field(gt=0)
    pence: int = Field(ge=0, le=10**11, strict=True)


Change = Annotated[Repeat | Salary | Funding, Field(discriminator="type")]
parse_change = TypeAdapter(Change).validate_python


def details(op: ScenarioOp) -> Change:
    return parse_change(op.options)


def active(op: ScenarioOp, day: date) -> bool:
    assert op.expected_date
    return op.expected_date <= day <= (details(op).until or date.max)


def funding_rows(
    session: Session, rule: TransferRule, start: date, end: date
) -> list[tuple[ExpectedMovement, ExpectedMovement]]:
    """Replace whole, unmatched scheduled pairs only. Never add a third leg."""
    accounts = (rule.source_account_id, rule.dest_account_id)
    rows = list(
        session.scalars(
            select(ExpectedMovement)
            .where(
                ExpectedMovement.household_id == rule.household_id,
                ExpectedMovement.source_type == ExpectedSource.transfer_rule,
                ExpectedMovement.source_id == rule.id,
                ExpectedMovement.account_id.in_(accounts),
                ExpectedMovement.expected_date > start,
                ExpectedMovement.expected_date <= end,
            )
            .order_by(ExpectedMovement.expected_date)
        )
    )
    amounts = {
        mid: amount
        for aid in accounts
        for mid, _, amount in _movement_rows(session, aid, start, end, include_zero=True)
    }
    by_key = {(m.account_id, m.expected_date): m for m in rows}
    pairs = []
    for debit in rows:
        if debit.account_id != accounts[0]:
            continue
        credit = by_key.get((accounts[1], debit.expected_date))
        if (
            credit
            and debit.amount_pence <= 0
            and debit.amount_pence == -credit.amount_pence
            and amounts.get(debit.id) == debit.amount_pence
            and amounts.get(credit.id) == credit.amount_pence
        ):
            pairs.append((debit, credit))
    # The scheduler skips fixed zero shares (evaluate returns None).
    # Reconstruct only their scheduled dates in memory, never a dismissed,
    # settled or incomplete pair, and never a missing estimate.
    raw = json.loads(rule.amount_spec)
    if raw.get("kind") == "fixed" and raw.get("effective_amounts"):
        present = {m.expected_date for m in rows}
        for day in transfer_rules.occurrences(rule, end, start, session=session):
            if (
                day > start
                and day not in present
                and transfer_rules.fixed_amount_at(rule, day) == 0
            ):
                pairs.append(
                    (
                        ExpectedMovement(account_id=accounts[0], expected_date=day, amount_pence=0),
                        ExpectedMovement(account_id=accounts[1], expected_date=day, amount_pence=0),
                    )
                )
    return sorted(pairs, key=lambda pair: pair[0].expected_date)


def salary_rows(
    session: Session,
    emp: Employment,
    ops: list[ScenarioOp],
    start: date,
    end: date,
    *,
    shifted_ids: tuple[int, ...] = (),
) -> list[tuple[ExpectedMovement, int]]:
    """Reprice scheduled forecasts in statutory order, carrying PAYE deltas per year."""
    from functools import cache

    from app.domain.schedule import _employment_net_estimate
    from app.persistence.models import ExpectedMatch, TaxRuleSet

    # Shifted receipts keep their original pay date for salary eligibility.
    # Avoid pulling unrelated overdue pay into the cumulative calculation.
    in_scope = (ExpectedMovement.expected_date > start) & (ExpectedMovement.expected_date <= end)
    if shifted_ids:
        in_scope |= ExpectedMovement.id.in_(shifted_ids)
    rows = list(
        session.execute(
            select(PayrollRun, ExpectedMovement)
            .join(ExpectedMovement, ExpectedMovement.source_id == PayrollRun.id)
            .where(
                PayrollRun.employment_id == emp.id,
                ExpectedMovement.household_id == emp.household_id,
                ExpectedMovement.source_type == ExpectedSource.payroll_run,
                ExpectedMovement.account_id == emp.paid_into_account_id,
                ExpectedMovement.dismissed_at.is_(None),
                in_scope,
            )
        )
    )

    # One employer, one preview. Never reuse tax tables or YTD history after an edit.
    @cache
    def lookup(year: str) -> TaxRuleSet:
        return payrun.forecast_rules(session, emp, year, allow_stale=True)

    history = payrun.payroll_history(session, emp, with_components=True) if rows else []
    protected = protected_run_ids(session, [r for r, _ in rows]) if rows else set()
    outdated = (
        frozenset(r.id for r in payrun.outdated_forecasts(session, emp, lookup=lookup))
        if rows
        else frozenset()
    )
    carry: dict[str, tuple[int, int]] = {}
    result = []
    seen: set[int] = set()
    for run, movement in sorted(rows, key=lambda pair: payrun.effective_pay_date(emp, pair[0])):
        if run.id in protected:
            continue
        change = next((details(o) for o in ops if active(o, run.pay_date)), None)
        gross_delta, tax_delta = carry.get(run.tax_year, (0, 0))
        if change is None and not (gross_delta or tax_delta):
            continue
        if (
            run.forecast_stale
            or run.id in outdated
            or run.id in seen
            or movement.expected_date != run.pay_date
            or movement.amount_pence != run.net_pence
        ):
            raise ValueError("Payroll forecast is stale or inconsistent. Check Salary first.")
        seen.add(run.id)
        snapshot = json.loads(run.calculation_inputs or "{}")
        if (
            "taxable_pence" not in snapshot
            or sum(c.forecast_pence for c in run.components if c.kind in payrun.EARNING)
            != run.gross_pence
        ):
            raise ValueError("Missing taxable payroll inputs. Check Salary first.")

        def component(kind: PayrollComponentKind, row: PayrollRun = run) -> int:
            return sum(c.forecast_pence for c in row.components if c.kind == kind)

        leave = snapshot.get("unpaid_leave_days")
        preview = payrun.generate(
            session,
            emp,
            start=run.period_start,
            end=_forecast_calendar(emp, run)[2],
            pay_date=run.pay_date,
            bonus_pence=component(PayrollComponentKind.bonus) - run.planned_bonus_pence,
            allowance_pence=component(PayrollComponentKind.allowance),
            unpaid_leave_days=Decimal(leave) if leave is not None else None,
            unpaid_leave_pence=snapshot.get(
                "unpaid_leave_fixed_pence", -component(PayrollComponentKind.unpaid_leave)
            ),
            allow_stale_rules=True,
            preview=payrun.SalaryPreview(
                change.adjusted if isinstance(change, Salary) else int,
                gross_delta,
                tax_delta,
                outdated,
                history,
                lookup,
            ),
        )
        taxable = json.loads(preview.calculation_inputs or "{}")["taxable_pence"]
        carry[run.tax_year] = (
            gross_delta + taxable - int(snapshot["taxable_pence"]),
            tax_delta
            - component(PayrollComponentKind.tax, preview)
            + component(PayrollComponentKind.tax),
        )
        result.append((movement, preview.net_pence))
    for estimate in session.scalars(
        select(ExpectedMovement).where(
            ExpectedMovement.household_id == emp.household_id,
            ExpectedMovement.source_type == ExpectedSource.employment,
            ExpectedMovement.source_id == emp.id,
            ExpectedMovement.account_id == emp.paid_into_account_id,
            ExpectedMovement.dismissed_at.is_(None),
            ~ExpectedMovement.id.in_(select(ExpectedMatch.movement_id)),
            in_scope,
        )
    ):
        change = next((details(o) for o in ops if active(o, estimate.expected_date)), None)
        if isinstance(change, Salary):
            net = _employment_net_estimate(session, emp, estimate.expected_date, change.adjusted)
            if net is None:
                raise ValueError("Check annual pay, adjustment and tax settings in Salary")
            result.append((estimate, net))
    return sorted(result, key=lambda pair: pair[0].expected_date)
