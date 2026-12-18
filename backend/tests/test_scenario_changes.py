from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.domain import payrun, scenario, schedule
from app.domain.scenario_changes import Funding, Repeat, Salary
from app.persistence.models import (
    Account,
    ExpectedMovement,
    Frequency,
    PayrollRun,
    ScenarioOpKind,
    TransferRule,
)
from tests.test_payroll_projection_audit import TODAY, employment


def test_anchored_series():
    first = date(2024, 1, 31)
    repeat = Repeat(type="repeat", unit="months", interval=1, count=3)
    assert list(repeat.dates(first, date(2024, 1, 1), date(2024, 6, 1))) == [
        first,
        date(2024, 2, 29),
        date(2024, 3, 31),
    ]
    assert list(repeat.dates(first, date(2024, 3, 31), date(2026, 5, 1))) == []
    last = Repeat(type="repeat", unit="months", interval=3, month_end=True)
    assert list(last.dates(date(2025, 1, 2), date(2025, 1, 1), date(2025, 5, 1))) == [
        date(2025, 1, 31),
        date(2025, 4, 30),
    ]
    custom = Repeat(type="repeat", unit="weeks", interval=3, until=TODAY + timedelta(days=42))
    assert list(custom.dates(TODAY, TODAY, TODAY + timedelta(days=70))) == [
        TODAY + timedelta(days=21),
        TODAY + timedelta(days=42),
    ]


def test_annual_total_and_edit(session, household):
    _, a, _ = employment(session, household)
    s = scenario.create_scenario(session, household.id, "Year")
    kwargs = dict(
        kind=ScenarioOpKind.add,
        account_id=a.id,
        expected_date=TODAY + timedelta(days=1),
        label="Extra",
        options=Repeat(type="repeat", unit="months", interval=1, count=12),
    )
    op = scenario.add_op(session, s, amount_pence=50000, **kwargs)
    result = scenario.run(session, s, a, 365, TODAY)
    assert sum(bool(d.movements_pence) for d in result.projection.days) == 12
    assert result.projection.days[-1].balance_pence == 600000
    assert result.baseline.days[-1].balance_pence == 0
    scenario.add_op(session, s, amount_pence=-200, replace=op, **kwargs)
    assert len(s.ops) == 1
    assert scenario.run(session, s, a, 365, TODAY).projection.days[-1].balance_pence == -2400
    session.delete(op)
    session.flush()
    session.expire(s)
    assert scenario.run(session, s, a, 365, TODAY).projection.days[-1].balance_pence == 0


@pytest.mark.parametrize(
    ("mode", "value", "positive"),
    [("percent", 1000, True), ("delta", -120000, False), ("replace", 4200000, True)],
)
def test_payroll_only_replaces_projected_net(session, household, mode, value, positive):
    emp, account, _ = employment(session, household)
    run = payrun.generate(
        session, emp, start=date(2025, 4, 1), end=date(2025, 4, 30), pay_date=date(2025, 4, 25)
    )
    schedule.rematerialize_payroll_run(session, run, today=TODAY)
    original = run.net_pence
    s = scenario.create_scenario(session, household.id, "Pay")
    kwargs = dict(
        kind=ScenarioOpKind.add,
        account_id=account.id,
        expected_date=TODAY,
        label="Pay",
        options=Salary(
            type="salary", employer_id=emp.id, mode=mode, value=value, until=run.pay_date
        ),
    )
    scenario.add_op(session, s, **kwargs)
    with pytest.raises(ValueError, match="Overlapping"):
        scenario.add_op(session, s, **kwargs)
    result = scenario.run(session, s, account, 60, TODAY)
    delta = result.projection.days[-1].balance_pence - original
    assert (0 < delta < 50000) if positive else (-10000 < delta < 0)
    assert result.baseline.days[-1].balance_pence == original
    assert session.scalars(select(PayrollRun)).all() == [run]
    assert run.net_pence == session.scalar(select(ExpectedMovement)).amount_pence == original
    assert not session.dirty and not session.new

    # Shift the same unpaid salary past its original payday. The temporary
    # rate still applies to that payroll even after the real payday elapses.
    shifted = run.pay_date + timedelta(days=5)
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.shift,
        expected_movement_id=session.scalar(select(ExpectedMovement)).id,
        expected_date=shifted,
    )
    for start in (run.pay_date, run.pay_date + timedelta(days=1)):
        moved = scenario.run(session, s, account, 10, start)
        assert moved.baseline.days[-1].balance_pence == 0
        assert moved.projection.days[-1].balance_pence == original + delta
        assert not session.dirty and not session.new


@pytest.mark.parametrize("baseline", [12000, 0, None])
def test_transfer_remains_balanced(session, household, baseline):
    _, account, profile = employment(session, household)
    pot = Account(household_id=household.id, type="joint", opening_date=TODAY, name="Bills")
    session.add(pot)
    session.flush()
    rule = TransferRule(
        household_id=household.id,
        name="Move",
        source_account_id=account.id,
        dest_account_id=pot.id,
        amount_spec='{"kind":"fixed","pence":12000}',
        frequency=Frequency.monthly,
        day_of_month=20,
        start_date=TODAY.replace(day=20),
    )
    session.add(rule)
    session.flush()
    if baseline is None:
        rule.amount_spec = (
            '{"kind":"fixed","pence":0,"effective_amounts":[{"date":"2025-04-20","pence":0}]}'
        )
    schedule.rematerialize_transfer_rule(session, rule, today=TODAY)
    if baseline == 0:
        for movement in session.scalars(select(ExpectedMovement)):
            movement.amount_pence = 0
        session.flush()
    s = scenario.create_scenario(session, household.id, "Split")
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="Move",
        expected_date=TODAY,
        account_id=account.id,
        options=Funding(type="funding", rule_id=rule.id, pence=5000),
    )
    for a, sign in [(account, -1), (pot, 1)]:
        result = scenario.run(session, s, a, 25, TODAY)
        assert result.projection.days[-1].balance_pence == sign * 5000
        assert result.baseline.days[-1].balance_pence == sign * (baseline or 0)
    if baseline is None:
        assert session.scalar(select(ExpectedMovement)) is None

    from fastapi import HTTPException

    from app.api.v1.scenarios import _check_layer, _scope

    option = Funding(type="funding", rule_id=rule.id, pence=5000)
    session.delete(rule)
    session.flush()
    _check_layer(session, s, profile)
    with pytest.raises(HTTPException):
        _check_layer(session, s, None)
    with pytest.raises(HTTPException):
        _scope(session, household.id, profile, account.id, None, option, creating=True)


def test_salary_preview_beyond_published_rules(session, household):
    today = date(2030, 4, 10)
    emp, account, _ = employment(session, household, start=today)
    run = payrun.generate(
        session,
        emp,
        start=today,
        end=date(2030, 4, 30),
        pay_date=date(2030, 4, 28),
        allow_stale_rules=True,
    )
    schedule.rematerialize_payroll_run(session, run, today=today)
    s = scenario.create_scenario(session, household.id, "Next year")
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="Raise",
        expected_date=today,
        account_id=account.id,
        options=Salary(type="salary", employer_id=emp.id, mode="percent", value=1000),
    )
    result = scenario.run(session, s, account, 30, today)
    assert result.projection.days[-1].balance_pence > run.net_pence
    assert result.baseline.days[-1].balance_pence == run.net_pence


def test_paired_shift_uses_last_date_and_ignores_settled_pair(session, household):
    from app.persistence.models import ExpectedMatch, Transaction, TransactionStatus

    _, a, _ = employment(session, household)
    b = Account(household_id=household.id, type="joint", opening_date=TODAY, name="Joint")
    session.add(b)
    session.flush()
    rule = TransferRule(
        household_id=household.id,
        name="Fund",
        source_account_id=a.id,
        dest_account_id=b.id,
        amount_spec='{"kind":"fixed","pence":4000}',
        frequency=Frequency.monthly,
        day_of_month=20,
        start_date=TODAY.replace(day=20),
    )
    session.add(rule)
    session.flush()
    schedule.rematerialize_transfer_rule(session, rule, today=TODAY, horizon_days=25)
    s = scenario.create_scenario(session, household.id, "Move twice")
    legs = list(session.scalars(select(ExpectedMovement).order_by(ExpectedMovement.account_id)))
    assert len(legs) == 2
    for day, leg in enumerate(legs, 21):
        scenario.add_op(
            session,
            s,
            kind=ScenarioOpKind.shift,
            expected_movement_id=leg.id,
            expected_date=TODAY.replace(day=day),
        )
    for account, amount in [(a, -4000), (b, 4000)]:
        result = scenario.run(session, s, account, 25, TODAY)
        assert [
            (d.date.day, d.movements_pence) for d in result.projection.days if d.movements_pence
        ] == [(22, amount)]
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="Reprice",
        account_id=a.id,
        expected_date=TODAY,
        options=Funding(type="funding", rule_id=rule.id, pence=6000),
    )
    for account, amount in [(a, -6000), (b, 6000)]:
        after_due = scenario.run(session, s, account, 3, TODAY.replace(day=21))
        assert after_due.projection.days[0].movements_pence == amount
    for leg in legs:
        txn = Transaction(
            account_id=leg.account_id,
            amount_pence=leg.amount_pence,
            payee="Done",
            date=leg.expected_date,
            status=TransactionStatus.cleared,
        )
        session.add(txn)
        session.flush()
        session.add(ExpectedMatch(movement_id=leg.id, transaction_id=txn.id, matched_pence=4000))
    session.flush()
    for account in (a, b):
        result = scenario.run(session, s, account, 25, TODAY)
        assert result.projection.days == result.baseline.days


def test_zero_salary_can_be_replaced_without_changing_baseline(session, household):
    from app.domain import payroll

    emp, account, _ = employment(session, household)
    payroll.add_salary_revision(session, emp, date(2025, 4, 1), 0)
    schedule.rematerialize_employment(session, emp, today=TODAY, horizon_days=30)
    s = scenario.create_scenario(session, household.id, "New pay")
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="New pay",
        expected_date=TODAY,
        account_id=account.id,
        options=Salary(type="salary", employer_id=emp.id, mode="replace", value=3600000),
    )
    result = scenario.run(session, s, account, 30, TODAY)
    assert result.baseline.days[-1].balance_pence == 0
    assert result.projection.days[-1].balance_pence > 0


def test_negative_salary():
    with pytest.raises(ValueError, match="negative"):
        Salary(type="salary", employer_id=1, mode="delta", value=-200).adjusted(100)


def test_temporary_estimate_does_not_touch_other_employer(session, household):
    from app.domain import payroll
    from app.persistence.models import Employment

    job, account, profile = employment(session, household)
    other = Employment(
        household_id=household.id,
        profile_id=profile.id,
        employer="Second",
        salary_policy=job.salary_policy,
        jurisdiction=job.jurisdiction,
        contracted_hours=job.contracted_hours,
        start_date=job.start_date,
        payday_rule=job.payday_rule,
        paid_into_account_id=account.id,
    )
    session.add(other)
    session.flush()
    payroll.add_salary_revision(session, other, other.start_date, 2400000)
    payroll.add_tax_code_revision(session, other, other.start_date, "BR")
    for emp in (job, other):
        schedule.rematerialize_employment(session, emp, today=TODAY, horizon_days=60)
    s = scenario.create_scenario(session, household.id, "Raise")
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="Raise",
        expected_date=TODAY,
        account_id=account.id,
        options=Salary(
            type="salary", mode="delta", employer_id=job.id, value=120000, until=date(2025, 4, 30)
        ),
    )
    before = [(m.id, m.amount_pence) for m in session.scalars(select(ExpectedMovement))]
    result = scenario.run(session, s, account, 60, TODAY)
    april = date(2025, 4, 28)
    april_total = schedule._employment_net_estimate(session, other, april)
    april_total += schedule._employment_net_estimate(session, job, april, lambda a: a + 120000)
    assert result.projection.days[17].movements_pence == april_total
    assert result.baseline.days[47].movements_pence == result.projection.days[47].movements_pence
    assert before == [(m.id, m.amount_pence) for m in session.scalars(select(ExpectedMovement))]


def test_salary_preview_never_flags_other_forecasts(session, household):
    emp, account, _ = employment(session, household)
    this = payrun.generate(
        session, emp, start=date(2025, 4, 1), end=date(2025, 4, 30), pay_date=date(2025, 4, 28)
    )
    schedule.rematerialize_payroll_run(session, this, today=TODAY)
    later = payrun.generate(
        session, emp, start=date(2026, 4, 1), end=date(2026, 4, 30), pay_date=date(2026, 4, 28)
    )
    later.calculation_inputs = "{}"
    session.flush()
    s = scenario.create_scenario(session, household.id, "Isolated preview")
    scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        account_id=account.id,
        expected_date=TODAY,
        label="Rise",
        options=Salary(type="salary", employer_id=emp.id, mode="percent", value=1000),
    )
    assert not later.forecast_stale
    scenario.run(session, s, account, 30, TODAY)
    session.flush()
    session.refresh(later)
    assert not later.forecast_stale
    payrun.flag_outdated_forecasts(session, emp)
    assert later.forecast_stale


def test_salary_cleanup_after_employer_removed(session, household):
    from fastapi import HTTPException

    from app.api.v1.scenarios import _scope, delete_op, list_ops

    _, account, profile = employment(session, household)
    options = Salary(type="salary", employer_id=123456, mode="delta", value=1000)
    s = scenario.create_scenario(session, household.id, "Old job")
    op = scenario.add_op(
        session,
        s,
        kind=ScenarioOpKind.add,
        label="Old job",
        account_id=account.id,
        expected_date=TODAY,
        options=options,
    )
    with pytest.raises(HTTPException):
        _scope(session, household.id, profile, account.id, None, options, creating=True)
    with pytest.raises(HTTPException):
        list_ops(s.id, household, session, None)
    assert list_ops(s.id, household, session, profile)[0].id == op.id
    delete_op(s.id, op.id, household, session, "test", profile)
    session.flush()
    session.expire(s)
    assert not list_ops(s.id, household, session, profile)


def test_missing_inputs_and_private_scope(session, household):
    from fastapi import HTTPException

    from app.api.v1.scenarios import _scope
    from app.domain.scenario_changes import salary_rows
    from app.persistence.models import ScenarioOp

    emp, account, _ = employment(session, household)
    options = Salary(type="salary", employer_id=emp.id, mode="percent", value=200)
    with pytest.raises(HTTPException) as denied:
        _scope(session, household.id, None, account.id, None, options)
    assert denied.value.status_code == 404
    schedule.rematerialize_employment(session, emp, today=TODAY, horizon_days=60)
    emp.payday_rule = None
    op = ScenarioOp(expected_date=TODAY, options=options.model_dump(mode="json"))
    with pytest.raises(ValueError, match="tax settings"):
        salary_rows(session, emp, [op], TODAY, TODAY + timedelta(days=60))


def test_salary_preview_reuses_history_and_rules_only_for_this_request(session, household):
    import calendar

    from sqlalchemy import event

    from app.domain.scenario_changes import salary_rows
    from app.persistence.models import ScenarioOp

    today = date(2025, 4, 1)
    emp, _, _ = employment(session, household, start=today)
    for i in range(12):
        year, month = divmod(2025 * 12 + 3 + i, 12)
        month += 1
        run = payrun.generate(
            session,
            emp,
            start=date(year, month, 1),
            end=date(year, month, calendar.monthrange(year, month)[1]),
            pay_date=date(year, month, 28),
            allow_stale_rules=True,
        )
        schedule.rematerialize_payroll_run(session, run, today=today)
    session.flush()
    op = ScenarioOp(
        expected_date=today,
        options=Salary(type="salary", employer_id=emp.id, mode="percent", value=500).model_dump(
            mode="json"
        ),
    )
    session.expire_all()
    statements = []

    def record(conn, cursor, sql, params, ctx, many):
        statements.append(sql)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        rows = salary_rows(session, emp, [op], today, today + timedelta(days=365))
    finally:
        event.remove(connection, "before_cursor_execute", record)
    assert len(rows) == 12
    assert all(net > movement.amount_pence for movement, net in rows)
    assert all(sql.startswith("SELECT") for sql in statements)
    assert sum("FROM tax_rule_set" in sql for sql in statements) <= 4
    assert sum("FROM payroll_component" in sql for sql in statements) <= 2
    assert len(statements) < 110

    run.forecast_stale = True
    session.flush()
    with pytest.raises(ValueError, match="stale"):
        salary_rows(session, emp, [op], today, today + timedelta(days=365))
