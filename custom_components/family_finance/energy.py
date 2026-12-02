"""Configured recorder statistics to idempotent daily watt-hour readings."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .api import FamilyFinanceClient, FamilyFinanceError

HOUR = timedelta(hours=1)


class EnergyStatistics:
    def __init__(self, hass: HomeAssistant, client: FamilyFinanceClient) -> None:
        self.hass = hass
        self.client = client
        self._seen: dict[date, int] = {}
        self._meter: str | None = None

    async def _discover(self) -> tuple[str, str | None]:
        if "recorder" not in self.hass.config.components:
            return "recorder_unavailable", None
        if "energy" not in self.hass.config.components:
            return "no_source", None
        from homeassistant.components.energy import async_get_manager

        manager = await async_get_manager(self.hass)
        sources = (manager.data or {}).get("energy_sources", [])
        meters = {
            meter for source in sources if source["type"] == "grid"
            for flow in (source, *source.get("flow_from", []))
            if (meter := flow.get("stat_energy_from"))
        }
        if not meters:
            return "no_source", None
        if len(meters) > 1:
            return "multiple_sources", None
        meter = next(iter(meters))
        status = await self._meter_status(meter)
        return status, meter if status == "ready" else None

    async def _meter_status(self, meter: str) -> str:
        if "recorder" not in self.hass.config.components:
            return "recorder_unavailable"
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import get_metadata

        metadata = await get_instance(self.hass).async_add_executor_job(
            lambda: get_metadata(self.hass, statistic_ids={meter})
        )
        if meter not in metadata:
            return "unsupported_source"
        _, statistic = metadata[meter]
        if not statistic["has_sum"] or statistic["unit_of_measurement"] not in EnergyConverter.VALID_UNITS:
            return "unsupported_source"
        return "ready"

    async def poll(self) -> None:
        config = await self.client.async_energy_config()
        meter = config.get("meter_entity")
        verified = None
        if not meter and config.get("auto_link") and self.client.has_service_token:
            status, candidate = await self._discover()
            if candidate is not None or config.get("discovery_status") != status:
                config = await self.client.async_discover_energy(status, candidate)
                meter = config.get("meter_entity")
                verified = candidate
        if meter != self._meter:
            self._seen.clear()
            self._meter = meter
        if not meter:
            return
        status = "ready" if meter == verified else await self._meter_status(meter)
        if ("auto_link" in config and self.client.has_service_token and meter != verified
                and config.get("discovery_status") != status):
            await self.client.async_discover_energy(status, checked_meter=meter)
        if status != "ready":
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        end = dt_util.start_of_local_day(dt_util.now())
        start = dt_util.start_of_local_day(end - timedelta(days=7))
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.as_utc(start) - HOUR,
            dt_util.as_utc(end),
            {meter},
            "hour",
            {"energy": "Wh"},
            {"change"},
        )
        self._seen = {day: wh for day, wh in self._seen.items() if day >= start.date()}
        for day, wh in _completed_days(rows.get(meter, []), start, end):
            if self._seen.get(day) != wh:
                try:
                    await self.client.async_record_energy(
                        day, wh, meter if "auto_link" in config else None)
                except FamilyFinanceError as exc:
                    if exc.status == 409:  # A meter change invalidated this poll.
                        return
                    raise
                self._seen[day] = wh


def _completed_days(
    rows: list[dict[str, Any]], start: datetime, end: datetime,
) -> Iterator[tuple[date, int]]:
    """Sum Recorder changes only for local days with a real baseline and every hour."""
    hourly: dict[float, float] = {}
    for row in rows:
        change = row.get("change")
        if (isinstance(change, bool) or not isinstance(change, (int, float))
                or not math.isfinite(change) or change < 0):
            continue
        begin = row.get("start")
        if isinstance(begin, datetime):
            begin = begin.timestamp()
        if isinstance(begin, (int, float)) and math.isfinite(begin):
            hourly[begin] = change

    # HA's daily aggregation reports a full date bucket even when samples are
    # missing. Its first change can also include the entire meter total when
    # there is no earlier sample. Require the preceding hour as a baseline.
    day_start = start
    while day_start < end:
        day_end = dt_util.start_of_local_day(day_start + timedelta(days=1))
        first = int(day_start.timestamp())
        last = int(day_end.timestamp())
        hours = range(first, last, 3600)
        if first - 3600 in hourly and all(hour in hourly for hour in hours):
            yield day_start.date(), round(math.fsum(hourly[hour] for hour in hours))
        day_start = day_end
