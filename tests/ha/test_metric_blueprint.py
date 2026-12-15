"""Verify dynamic opt-in targets and crossing semantics through real HA automations."""
from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock, patch

from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.family_finance.const import DOMAIN


async def test_threshold_blueprint_tracks_new_targets_and_ignores_reload(hass, mock_api):
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://synthetic", "household_id": 1},
                            options={"accounts_mode": "all"})
    entry.add_to_hass(hass)

    def account(number, pounds):
        return {"family": "accounts", "id": f"account:{number}", "name": f"Sample {number}",
                "value": str(pounds), "unit": "GBP"}

    with patch("custom_components.family_finance.api.FamilyFinanceClient.async_fetch_items",
               new_callable=AsyncMock, return_value=[account(11, 100)]) as fetch:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        first = next(s.entity_id for s in hass.states.async_all("sensor")
                     if s.attributes.get("family_finance_account_id") == "11")
        path = Path("blueprints/automation/family_finance/metric_threshold.yaml")
        target = Path(hass.config.path(str(path)))
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(path, target)
        automations = []
        for name, entities in [("all", []), ("one", [first])]:
            automations.append({"alias": name, "use_blueprint": {
                "path": "family_finance/metric_threshold.yaml", "input": {
                    "household": entry.entry_id, "family": "accounts", "threshold": 100,
                    "selected": entities, "actions": [{"event": f"metric_{name}",
                    "event_data": {"name": "{{ trigger.name }}", "old": "{{ trigger.from_value }}",
                                   "new": "{{ trigger.to_value }}"}}]}}})
        assert await async_setup_component(hass, "automation", {"automation": automations})
        await hass.async_block_till_done()
        all_events, one_events = [], []
        hass.bus.async_listen("metric_all", lambda ev: all_events.append(dict(ev.data)))
        hass.bus.async_listen("metric_one", lambda ev: one_events.append(dict(ev.data)))

        async def refresh(*items):
            fetch.return_value = list(items)
            await hass.data[DOMAIN][entry.entry_id].async_refresh()
            await hass.async_block_till_done()

        await refresh(account(11, 99), account(12, 101))
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await refresh(account(11, 99), account(12, 99))
        assert [r["name"] for r in all_events] == ["Sample 11", "Sample 12"]
        assert one_events == [{"name": "Sample 11", "old": 100, "new": 99}]

        # A removed source cannot supply a baseline to a later discovery.
        await refresh(account(12, 101))
        await refresh(account(11, 80), account(12, 100))
        assert len(all_events) == 2


async def test_saved_threshold_membership_recovers_without_retaining_amounts(hass, mock_api):
    from homeassistant.core import callback
    from custom_components.family_finance.trigger import async_attach_trigger

    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://synthetic", "household_id": 1},
                            options={"goals_mode": "all"})
    entry.add_to_hass(hass)
    goal = {"family": "goals", "id": "goal:7", "name": "Workshop goal", "unit": "%"}
    with patch("custom_components.family_finance.api.FamilyFinanceClient.async_fetch_items",
               new_callable=AsyncMock, return_value=[{**goal, "value": 68}]) as fetch:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        events = []

        @callback
        def action(variables, context=None):
            events.append(variables["trigger"])

        config = {"entry_id": entry.entry_id, "family": "goals", "entities": [], "threshold": 90}
        info = {"domain": "automation", "name": "test",
                "trigger_data": {"id": "0", "idx": "0", "alias": None},
                "variables": {"this": {"attributes": {"id": "sample-rule"}}}}
        remove = await async_attach_trigger(hass, config, action, info)
        saved = dict(entry.data["metric_threshold_states"])
        assert list(saved.values()) == [{"goal:7": False}]
        remove()
        assert not entry.data["metric_threshold_states"]

        # Recreate the persisted entry data as it would be available after shutdown.
        hass.config_entries.async_update_entry(entry, data={**entry.data, "metric_threshold_states": saved})
        fetch.return_value = [{**goal, "value": 94}]
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        remove = await async_attach_trigger(hass, config, action, info)
        await hass.async_block_till_done()
        assert [(row["from_value"], row["to_value"]) for row in events] == [(None, 94)]
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        await hass.async_block_till_done()
        assert len(events) == 1
        assert list(entry.data["metric_threshold_states"].values()) == [{"goal:7": True}]
        remove()
