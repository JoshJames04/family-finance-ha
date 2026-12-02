"""Recorder daily changes are the only energy-ingestion source."""

from datetime import timedelta
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.family_finance.api import FamilyFinanceError
from custom_components.family_finance.energy import EnergyStatistics, _completed_days


def _hours(begin, end, wh):
    return [
        {"start": hour, "change": wh, "sum": 900000}
        for hour in range(int(begin.timestamp()) - 3600, int(end.timestamp()), 3600)
    ]


async def test_daily_wh_changes_idempotent_missing_and_reset_safe(hass):
    hass.config.components.add("recorder")
    end = dt_util.start_of_local_day(dt_util.now())
    begin = dt_util.start_of_local_day(end - timedelta(days=1))
    valid = _hours(begin, end, 1250.4 / 24)
    rows = {"sensor.energy": [*valid, {"start": end.timestamp(), "change": 999999}]}
    client = Mock()
    client.async_energy_config = AsyncMock(
        return_value={"meter_entity": "sensor.energy"}
    )
    client.async_record_energy = AsyncMock()
    recorder = Mock()
    metadata = {"sensor.energy": (1, {"has_sum": True, "unit_of_measurement": "kWh"})}
    recorder.async_add_executor_job = AsyncMock(side_effect=[metadata, rows, metadata, rows])
    ingestion = EnergyStatistics(hass, client)
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        await ingestion.poll()
        await ingestion.poll()
    client.async_record_energy.assert_awaited_once_with(begin.date(), 1250, None)
    args = recorder.async_add_executor_job.call_args.args
    assert args[-3:] == ("hour", {"energy": "Wh"}, {"change"})


async def test_unconfigured_or_missing_statistics_never_fabricate_zero(hass):
    client = Mock()
    client.async_energy_config = AsyncMock(return_value={"meter_entity": None})
    client.async_record_energy = AsyncMock()
    ingestion = EnergyStatistics(hass, client)
    await ingestion.poll()
    client.async_record_energy.assert_not_called()


@pytest.mark.parametrize(("month", "day", "hours"), [(3, 29, 23), (10, 25, 25)])
def test_completed_dst_day_accepts_elapsed_hours(month, day, hours):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    timezone = ZoneInfo("Europe/London")
    begin = datetime(2026, month, day, tzinfo=timezone)
    end = begin + timedelta(days=1)
    rows = _hours(begin, end, 1000)
    with patch(
        "custom_components.family_finance.energy.dt_util.start_of_local_day",
        side_effect=lambda value: value.replace(hour=0, minute=0, second=0, microsecond=0),
    ):
        assert list(_completed_days(rows, begin, end)) == [(begin.date(), hours * 1000)]
        assert list(_completed_days(rows[1:], begin, end)) == []  # No baseline
        assert list(_completed_days(rows[:-1], begin, end)) == []  # Incomplete day
        for value in (None, -1, float("nan")):
            assert list(_completed_days([*rows[:-1], {**rows[-1], "change": value}],
                                        begin, end)) == []


@pytest.mark.parametrize(("legacy_grid", "previous_meter"), [
    (True, None), (False, None), (False, "sensor.previous_grid"),
])
async def test_automatic_mode_imports_from_the_current_grid(hass, legacy_grid, previous_meter):
    hass.config.components.update({"energy", "recorder"})
    end = dt_util.start_of_local_day(dt_util.now())
    begin = dt_util.start_of_local_day(end - timedelta(days=1))
    meter = "sensor.grid_import"
    client = Mock()
    client.async_energy_config = AsyncMock(
        return_value={"meter_entity": previous_meter, "auto_link": True})
    client.async_discover_energy = AsyncMock(return_value={"meter_entity": meter, "auto_link": True})
    client.async_record_energy = AsyncMock()
    manager = Mock(data={"energy_sources": [
        ({"type": "grid", "flow_from": [{"stat_energy_from": meter}]} if legacy_grid
         else {"type": "grid", "stat_energy_from": meter}),
        {"type": "gas", "stat_energy_from": "sensor.gas"},
    ]})
    recorder = Mock()
    recorder.async_add_executor_job = AsyncMock(side_effect=[
        {meter: (1, {"unit_of_measurement": "kWh", "has_sum": True})},
        {meter: _hours(begin, end, 1234 / 24)},
    ])
    with (
        patch("homeassistant.components.energy.async_get_manager", AsyncMock(return_value=manager)),
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
    ):
        await EnergyStatistics(hass, client).poll()
    client.async_discover_energy.assert_awaited_once_with("ready", meter)
    client.async_record_energy.assert_awaited_once_with(begin.date(), 1234, meter)

async def test_import_reads_real_recorder_daily_statistics(hass, tmp_path):
    from homeassistant.components.energy import async_get_manager
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from homeassistant.helpers import recorder as recorder_helper
    from homeassistant.setup import async_setup_component

    if initialize := getattr(recorder_helper, "async_initialize_recorder", None):
        initialize(hass)
    db_url = f"sqlite:///{tmp_path / 'recorder.db'}"
    assert await async_setup_component(hass, "recorder", {"recorder": {"db_url": db_url}})
    hass.config.components.add("energy")
    meter = "synthetic:grid"
    manager = await async_get_manager(hass)
    await manager.async_update({"energy_sources": [
        {"type": "grid", "flow_from": [{"stat_energy_from": meter}]},
    ]})
    end = dt_util.start_of_local_day(dt_util.now())
    begin = dt_util.start_of_local_day(end - timedelta(days=1))
    # One baseline before the day and hourly cumulative totals through its end.
    async_add_external_statistics(hass, {
        "statistic_id": meter, "source": "synthetic", "name": "Grid import",
        "unit_of_measurement": "kWh", "unit_class": "energy",
        "has_sum": True, "has_mean": False, "mean_type": 0,
    }, [
        {"start": dt_util.as_utc(begin) + timedelta(hours=hour),
         "state": 100 + (hour + 1) * 0.25, "sum": 100 + (hour + 1) * 0.25}
        for hour in range(-1, 24)
    ])
    await get_instance(hass).async_block_till_done()
    client = Mock()
    client.async_energy_config = AsyncMock(return_value={"meter_entity": None, "auto_link": True})
    client.async_discover_energy = AsyncMock(return_value={"meter_entity": meter, "auto_link": True})
    client.async_record_energy = AsyncMock()

    await EnergyStatistics(hass, client).poll()

    client.async_discover_energy.assert_awaited_once_with("ready", meter)
    assert client.async_record_energy.await_args_list == [call(begin.date(), 6000, meter)]


@pytest.mark.parametrize(("components", "token", "auto_link", "expected_status"), [
    (set(), True, True, "recorder_unavailable"),
    ({"recorder"}, True, True, "no_source"),
    ({"energy", "recorder"}, False, True, None),
    ({"energy", "recorder"}, True, False, None),
])
async def test_discovery_requires_an_enabled_connection(
    hass, components, token, auto_link, expected_status,
):
    hass.config.components.update(components)
    client = Mock(has_service_token=token)
    client.async_energy_config = AsyncMock(return_value={"meter_entity": None, "auto_link": auto_link})
    client.async_discover_energy = AsyncMock(return_value={"meter_entity": None})
    client.async_record_energy = AsyncMock()
    await EnergyStatistics(hass, client).poll()
    if expected_status is None:
        client.async_discover_energy.assert_not_awaited()
    else:
        client.async_discover_energy.assert_awaited_once_with(expected_status, None)
    client.async_record_energy.assert_not_awaited()


async def test_meter_switch_cancels_stale_poll_without_failing_coordinator(hass):
    hass.config.components.add("recorder")
    end = dt_util.start_of_local_day(dt_util.now())
    begin = dt_util.start_of_local_day(end - timedelta(days=1))
    client = Mock()
    client.async_energy_config = AsyncMock(
        return_value={"meter_entity": "sensor.grid", "auto_link": False, "discovery_status": "ready"})
    client.async_record_energy = AsyncMock(side_effect=FamilyFinanceError("HTTP 409", status=409))
    recorder = Mock(async_add_executor_job=AsyncMock(side_effect=[
        {"sensor.grid": (1, {"has_sum": True, "unit_of_measurement": "kWh"})},
        {"sensor.grid": _hours(begin, end, 100)},
    ]))
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        await EnergyStatistics(hass, client).poll()
    client.async_record_energy.assert_awaited_once()


async def test_manually_linked_gas_statistic_is_reported_but_not_ingested(hass):
    hass.config.components.add("recorder")
    meter = "sensor.gas"
    client = Mock()
    client.async_energy_config = AsyncMock(return_value={"meter_entity": meter, "auto_link": False})
    client.async_discover_energy = AsyncMock()
    client.async_record_energy = AsyncMock()
    recorder = Mock(async_add_executor_job=AsyncMock(
        return_value={meter: (1, {"has_sum": True, "unit_of_measurement": "m³"})}))

    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        await EnergyStatistics(hass, client).poll()

    client.async_discover_energy.assert_awaited_once_with("unsupported_source", checked_meter=meter)
    client.async_record_energy.assert_not_awaited()


async def test_multiple_dashboard_grid_sources_require_a_manual_choice(hass):
    hass.config.components.update({"energy", "recorder"})
    client = Mock()
    client.async_energy_config = AsyncMock(return_value={"meter_entity": None, "auto_link": True})
    client.async_discover_energy = AsyncMock(return_value={"meter_entity": None})
    client.async_record_energy = AsyncMock()
    manager = Mock(data={"energy_sources": [
        {"type": "grid", "stat_energy_from": "sensor.grid_one"},
        {"type": "grid", "stat_energy_from": "sensor.grid_two"},
    ]})
    with patch("homeassistant.components.energy.async_get_manager", AsyncMock(return_value=manager)):
        await EnergyStatistics(hass, client).poll()
    client.async_discover_energy.assert_awaited_once_with("multiple_sources", None)
    client.async_record_energy.assert_not_awaited()
