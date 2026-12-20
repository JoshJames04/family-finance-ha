"""Exact overtime valuation. Allocate only within one payroll window at a time."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import pay_calendar, paydays
from app.persistence.models import (
    Employment,
    OvertimeEntry,
    OvertimeStatus,
    PayrollRun,
    PayrollRunStatus,
)

# Stored hours are hundredths and multipliers are basis points. One unit is
# one millionth of a penny. Rate keys never pass through a displayed price.
SCALE = 1_000_000


def allocate(
    entries: Sequence[OvertimeEntry], method: str, rates: dict[int, int] | None = None
) -> dict[int, int]:
    """Value one period, optionally simulating effective multiplier changes."""
    amounts: dict[int, int] = {}
    groups: dict[tuple[int, int], list[tuple[int, date, int]]] = defaultdict(list)
    for row in entries:
        rate = row.hourly_rate_pence * (rates or {}).get(row.id, row.multiplier_bps)
        cents = int(Decimal(str(row.hours)) * 100)
        amounts[row.id], remainder = divmod(cents * rate, SCALE)
        if method == "by_rate":
            groups[row.employment_id, rate].append((remainder, row.work_date, row.id))
    for parts in groups.values():
        # Floors plus half-up rounded sum of residuals equals half-up rounding
        # the exact gross once. Never round a rate or intermediate pay.
        extra = (sum(part[0] for part in parts) + SCALE // 2) // SCALE
        for _, _, entry_id in sorted(parts, key=lambda p: (-p[0], p[1], p[2]))[:extra]:
            amounts[entry_id] += 1
    return amounts


def saved_method(run: PayrollRun) -> str:
    try:
        snapshot = json.loads(run.calculation_inputs or "{}")
        return "by_rate" if snapshot.get("overtime_rounding") == "by_rate" else "per_entry"
    except (ValueError, AttributeError):
        return "per_entry"


class Window(NamedTuple):
    end: date
    method: str
    run_id: int | None = None
    month: date | None = None


def _saved_window(run: PayrollRun) -> Window:
    from app.domain.payrun import payroll_month

    try:
        month = payroll_month(run)
    except (ValueError, TypeError, AttributeError):
        # Unreadable imported evidence must not disable the overtime page.
        month = run.period_end.replace(day=1)
    return Window(run.period_end, saved_method(run), run.id, month)


class Ledger:
    """One employment's approved groups, including peers outside a selected week."""

    def __init__(self, session: Session, employer: Employment):
        self.employer = employer
        self.rows = list(
            session.scalars(
                select(OvertimeEntry)
                .where(OvertimeEntry.employment_id == employer.id)
                .order_by(OvertimeEntry.work_date, OvertimeEntry.id)
            )
        )
        self.windows = [
            (r.period_start, _saved_window(r))
            for r in session.scalars(
                select(PayrollRun)
                .where(
                    PayrollRun.employment_id == employer.id,
                    PayrollRun.status != PayrollRunStatus.corrected,
                )
                .order_by(PayrollRun.id.desc())
            )
        ]
        self.groups: dict[Window, list[OvertimeEntry]] = defaultdict(list)
        self.pay: dict[int, int] = {}
        self.periods: dict[int, Window] = {}
        for row in self.rows:
            period = self.window(row.deferred_to or row.work_date)
            self.periods[row.id] = period
            if row.status == OvertimeStatus.approved:
                self.groups[period].append(row)
            else:
                # A provisional entry never takes a penny from approved work.
                self.pay.update(allocate([row], period.method))
        for period, rows in self.groups.items():
            self.pay.update(allocate(rows, period.method))

        # An unselected peer can change the confirmed amount. Include it in
        # the optimistic concurrency check, even across weeks and deferrals.
        self.context = ""
        if employer.overtime_rounding == "by_rate" or any(
            period.method == "by_rate" for _, period in self.windows
        ):
            state = [
                employer.overtime_rounding,
                employer.payday_rule,
                self.windows,
                [r.revision for r in self.rows if r.status == OvertimeStatus.approved],
            ]
            self.context = hashlib.sha256(json.dumps(state, default=str).encode()).hexdigest()

    def revision(self, row: OvertimeEntry) -> str:
        return row.revision + self.context

    def window(self, day: date) -> Window:
        for start, period in self.windows:
            if start <= day <= period.end:
                return period
        raw = self.employer.payday_rule
        end = day.replace(day=1)
        if raw:
            try:
                rule = pay_calendar.parse_rule(raw)
                if "cutoff_day" in raw:
                    end = pay_calendar.period_for_entry(
                        pay_calendar.parse_calendar(raw), day
                    ).cutoff
                elif rule.kind == paydays.RuleKind.weekly and rule.weekday is not None:
                    end = day + timedelta(days=(rule.weekday - day.weekday()) % 7)
                elif rule.kind == paydays.RuleKind.nightly:
                    end = day
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                end = day  # Unknown calendar: never merge across uncertain periods.
        return Window(end, self.employer.overtime_rounding)

    def preview(
        self,
        rows: list[OvertimeEntry],
        *,
        rates: dict[int, int] | None = None,
        moves: dict[int, date] | None = None,
        approve: bool = False,
    ) -> tuple[dict[int, int], int]:
        """Reprice source and destination together. Return selected pay and peer delta."""
        destinations = {
            r.id: self.window(moves[r.id]) if moves else self.periods[r.id] for r in rows
        }
        selected: dict[int, int] = {}
        affected: set[Window] = set()
        for row in rows:
            if approve or row.status == OvertimeStatus.approved:
                affected.update((self.periods[row.id], destinations[row.id]))
            else:
                selected.update(allocate([row], destinations[row.id].method, rates))
        others = 0
        for period in affected:
            peers = [r for r in self.groups.get(period, []) if r.id not in destinations]
            incoming = [
                r
                for r in rows
                if (approve or r.status == OvertimeStatus.approved) and destinations[r.id] == period
            ]
            amounts = allocate(peers + incoming, period.method, rates)
            others += sum(amounts[r.id] - self.pay[r.id] for r in peers)
            selected.update({r.id: amounts[r.id] for r in incoming})
        return selected, others
