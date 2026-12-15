"""Energy tariffs, consumption readings, cost estimation (#103)."""
from __future__ import annotations

from datetime import date as date_t

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert

from app.api import schemas
from app.api.audit import emit
from app.api.deps import ActorDep, HouseholdDep, ProfileDep, SessionDep
from app.domain import energy, financial_events, outbox, rbac
from app.persistence.models import (
    EnergyConfig,
    EnergyReading,
    EnergyTariff,
)

router = APIRouter(prefix="/energy", tags=["energy"])


@router.get("/tariffs", response_model=list[schemas.EnergyTariffOut])
def list_tariffs(household: HouseholdDep,
                 session: SessionDep) -> list[EnergyTariff]:
    return list(session.execute(
        select(EnergyTariff)
        .where(EnergyTariff.household_id == household.id)
        .order_by(EnergyTariff.effective_from)).scalars())


@router.post("/tariffs", response_model=schemas.EnergyTariffOut,
             status_code=201)
def upsert_tariff(body: schemas.EnergyTariffIn,
                  household: HouseholdDep, session: SessionDep,
                  actor: ActorDep) -> EnergyTariff:
    """Effective-dated upsert — posting the same date replaces the rate
    (corrections), a later date supersedes (a real price change)."""
    financial_events.evaluate_energy(session, household.id)
    t = session.execute(
        select(EnergyTariff).where(
            EnergyTariff.household_id == household.id,
            EnergyTariff.effective_from == body.effective_from)
    ).scalar_one_or_none()
    if t is None:
        t = EnergyTariff(household_id=household.id,
                         effective_from=body.effective_from,
                         unit_rate_millipence=body.unit_rate_millipence,
                         standing_charge_pence=body.standing_charge.pence)
        session.add(t)
    else:
        t.unit_rate_millipence = body.unit_rate_millipence
        t.standing_charge_pence = body.standing_charge.pence
    session.flush()
    emit(session, household.id, actor, "upsert", "energy_tariff", t.id,
         {"effective_from": str(t.effective_from)})
    financial_events.evaluate_energy(session, household.id)
    return t


@router.get("/readings", response_model=list[schemas.EnergyReadingOut])
def list_readings(
        household: HouseholdDep, session: SessionDep,
        start: date_t | None = None,
        end: date_t | None = None) -> list[EnergyReading]:
    q = select(EnergyReading).where(
        EnergyReading.household_id == household.id)
    if start:
        q = q.where(EnergyReading.date >= start)
    if end:
        q = q.where(EnergyReading.date <= end)
    return list(session.execute(
        q.order_by(EnergyReading.date)).scalars())


@router.post("/readings", response_model=schemas.EnergyReadingOut,
             status_code=201)
def upsert_reading(body: schemas.EnergyReadingIn,
                   household: HouseholdDep, session: SessionDep,
                   actor: ActorDep) -> EnergyReading:
    """A linked HA source may revise its own days. Manual entries take priority."""
    meter = None
    if body.source == "ha_statistics":
        # Older integrations omit the ID. Use their configured meter during
        # the add-on/integration upgrade window so later corrections still work.
        meter = session.scalar(select(EnergyConfig.meter_entity).where(
            EnergyConfig.household_id == household.id))
        if body.meter_entity is not None and body.meter_entity != meter:
            raise HTTPException(409, "the Home Assistant meter selection changed")
    elif body.meter_entity is not None:
        raise HTTPException(422, "only Home Assistant readings can include a meter")
    r = session.execute(
        select(EnergyReading).where(
            EnergyReading.household_id == household.id,
            EnergyReading.date == body.date)).scalar_one_or_none()
    if r is not None and body.source == "ha_statistics" and (
        r.source != "ha_statistics" or r.meter_entity != meter
    ):
        return r
    changed = r is None or r.wh != body.wh or r.source != body.source
    if not changed and r is not None:
        return r
    financial_events.evaluate_energy(session, household.id)
    if r is None:
        r = EnergyReading(household_id=household.id, date=body.date,
                          wh=body.wh, source=body.source, meter_entity=meter)
        session.add(r)
    else:
        r.wh = body.wh
        r.source = body.source
        r.meter_entity = meter
    session.flush()
    emit(session, household.id, actor, "upsert", "energy_reading", r.id,
         {"date": str(r.date), "source": r.source})
    if changed:
        outbox.emit(session, household.id, "energy.reading_updated", entity_kind="energy_reading",
                    entity_id=r.id, payload={"date": str(r.date), "source": r.source})
    financial_events.evaluate_energy(session, household.id)
    return r


@router.get("/estimate", response_model=schemas.EnergyEstimateOut)
def get_estimate(
        household: HouseholdDep, session: SessionDep,
        start: date_t | None = None,
        end: date_t | None = None) -> schemas.EnergyEstimateOut:
    """Estimated cost over an inclusive window (default: current
    month-to-date, maximum 731 days). Priced per-day under the effective tariff so a
    mid-window rate change splits naturally."""
    if start is None or end is None:
        today = date_t.today()
        start = start or today.replace(day=1)
        end = end or today
    est = energy.estimate(session, household.id, start, end)
    return schemas.EnergyEstimateOut(
        start=est.start, end=est.end,
        days=[schemas.EnergyDayOut(**vars(d)) for d in est.days],
        unit_pence=est.unit_pence, standing_pence=est.standing_pence,
        total_pence=est.total_pence, missing_days=est.missing_days)


@router.get("/config", response_model=schemas.EnergyConfigOut)
def get_config(household: HouseholdDep,
               session: SessionDep) -> schemas.EnergyConfigOut:
    cfg = session.execute(
        select(EnergyConfig).where(
            EnergyConfig.household_id == household.id)
    ).scalar_one_or_none()
    return (schemas.EnergyConfigOut.model_validate(cfg) if cfg else
            schemas.EnergyConfigOut(meter_entity=None, budget_category_id=None))


@router.put("/config", response_model=schemas.EnergyConfigOut)
def put_config(body: schemas.EnergyConfigIn,
               household: HouseholdDep, session: SessionDep,
               actor: ActorDep) -> EnergyConfig:
    financial_events.evaluate_energy(session, household.id)
    cfg = session.execute(
        select(EnergyConfig).where(
            EnergyConfig.household_id == household.id)
    ).scalar_one_or_none()
    if cfg is None:
        cfg = EnergyConfig(household_id=household.id)
        session.add(cfg)
    cfg.budget_category_id = body.budget_category_id
    if "meter_entity" in body.model_fields_set:
        cfg.meter_entity = body.meter_entity
        # An explicit legacy clear remains off until automatic mode is selected.
        cfg.auto_link = False
        cfg.discovery_status = None
    session.flush()
    emit(session, household.id, actor, "upsert", "energy_config", cfg.id,
         {"meter_entity": cfg.meter_entity})
    financial_events.evaluate_energy(session, household.id)
    return cfg


@router.patch("/config", response_model=schemas.EnergyConfigOut)
def patch_meter(
    body: schemas.EnergyMeterPatch, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, profile: ProfileDep,
) -> schemas.EnergyConfigOut:
    if not rbac.write_allowed(None, profile):
        raise HTTPException(403, "role cannot manage the energy meter")
    values = dict(meter_entity=body.meter_entity, auto_link=body.mode == "automatic",
                  discovery_status=None)
    financial_events.evaluate_energy(session, household.id)
    stmt = insert(EnergyConfig).values(household_id=household.id, **values)
    config_id = session.execute(stmt.on_conflict_do_update(
        index_elements=[EnergyConfig.household_id], set_=values)
        .returning(EnergyConfig.id)).scalar_one()
    emit(session, household.id, actor, "upsert", "energy_config", config_id,
         {"meter_entity": body.meter_entity, "mode": body.mode})
    financial_events.evaluate_energy(session, household.id)
    return get_config(household, session)


@router.post("/config/discovery", response_model=schemas.EnergyConfigOut)
def discover_meter(
    body: schemas.EnergyDiscoveryIn, request: Request, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
) -> schemas.EnergyConfigOut:
    if not getattr(request.state, "service_authenticated", False):
        raise HTTPException(403, "Home Assistant service authentication required")
    if body.checked_meter is not None:
        session.execute(update(EnergyConfig).where(
            EnergyConfig.household_id == household.id,
            EnergyConfig.meter_entity == body.checked_meter,
            EnergyConfig.discovery_status.is_distinct_from(body.status),
        ).values(discovery_status=body.status))
        return get_config(household, session)
    previous_meter = session.scalar(select(EnergyConfig.meter_entity).where(
        EnergyConfig.household_id == household.id))
    values = dict(meter_entity=body.meter_entity, discovery_status=body.status)
    stmt = insert(EnergyConfig).values(household_id=household.id, **values)
    config_id = session.scalar(stmt.on_conflict_do_update(
        index_elements=[EnergyConfig.household_id], set_=values,
        where=EnergyConfig.auto_link.is_(True) & or_(
            EnergyConfig.discovery_status.is_distinct_from(body.status),
            EnergyConfig.meter_entity.is_distinct_from(body.meter_entity),
        ),
    ).returning(EnergyConfig.id))
    if config_id is not None and previous_meter != body.meter_entity:
        emit(session, household.id, actor, "upsert", "energy_config", config_id,
             {"meter_entity": body.meter_entity, "mode": "automatic"})
    return get_config(household, session)


@router.get("/report", response_model=schemas.EnergyMonthReportOut)
def get_report(
        household: HouseholdDep, session: SessionDep,
        as_of: date_t | None = None,
        ) -> schemas.EnergyMonthReportOut:
    """Month-to-date estimate vs the configured energy budget with a
    month-end projection (issue #104). The projection extrapolates the
    average metered daily consumption at the current tariff."""
    r = energy.month_report(session, household.id, as_of, shared_only=True)
    est = r.estimate
    return schemas.EnergyMonthReportOut(
        month_start=r.month_start, month_end=r.month_end,
        through=r.through, unit_pence=est.unit_pence,
        standing_pence=est.standing_pence, total_pence=est.total_pence,
        missing_days=est.missing_days, budget_pence=r.budget_pence,
        variance_pence=r.variance_pence,
        projected_total_pence=r.projected_total_pence,
        projected_variance_pence=r.projected_variance_pence,
        avg_daily_wh=r.avg_daily_wh)


@router.delete("/tariffs/{tariff_id}", status_code=204)
def delete_tariff(
    tariff_id: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, profile: ProfileDep,
) -> Response:
    tariff = session.scalar(select(EnergyTariff).where(
        EnergyTariff.id == tariff_id, EnergyTariff.household_id == household.id))
    if tariff is None:
        raise HTTPException(404, "tariff not found")
    if not rbac.write_allowed(None, profile):
        raise HTTPException(403, "role cannot mutate this scope")
    financial_events.evaluate_energy(session, household.id)
    emit(session, household.id, actor, "delete", "energy_tariff", tariff.id,
         {"effective_from": str(tariff.effective_from)})
    session.delete(tariff)
    session.flush()
    financial_events.evaluate_energy(session, household.id)
    return Response(status_code=204)
