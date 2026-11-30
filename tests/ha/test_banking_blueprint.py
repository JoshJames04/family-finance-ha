"""Exercise the banking blueprint through HA's normal automation loader."""
from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock, patch

from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.family_finance.const import DOMAIN


async def test_banking_blueprint_scopes_named_accounts_and_expense_threshold(hass, mock_api):
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://synthetic", "household_id": 1},
                            options={"accounts_mode": "all"})
    entry.add_to_hass(hass)
    items = [{"family": "accounts", "id": f"account:{i}", "name": f"Account {i}",
              "value": "1.00", "unit": "GBP"} for i in (11, 12, 13)]
    with patch("custom_components.family_finance.api.FamilyFinanceClient.async_fetch_items",
               new_callable=AsyncMock, return_value=items):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        selected = [s.entity_id for s in hass.states.async_all("sensor")
                    if s.attributes.get("family_finance_account_id") in {"11", "12"}]
        assert len(selected) == 2

        path = Path("blueprints/automation/family_finance/banking_event.yaml")
        target = Path(hass.config.path(str(path)))
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(path, target)
        automations = []
        for name, extra in [("all", {}), ("selected", {"accounts": selected,
                                                       "expenses_only": True, "amount": 50.01})]:
            automations.append({"alias": name, "use_blueprint": {
                "path": "family_finance/banking_event.yaml", "input": {
                    "household": entry.entry_id, "actions": [{"event": f"banking_{name}_matched",
                    "event_data": {"seq": "{{ trigger.event.data.seq }}"}}], **extra}}})
        assert await async_setup_component(hass, "automation", {"automation": automations})
        await hass.async_block_till_done()
        seen_all, seen_selected = [], []
        hass.bus.async_listen("banking_all_matched", lambda ev: seen_all.append(ev.data["seq"]))
        hass.bus.async_listen("banking_selected_matched",
                              lambda ev: seen_selected.append(ev.data["seq"]))
        for seq, extra in enumerate([
            {"account_id": 11, "amount_pence": -5002},
            {"account_id": 12, "amount_pence": -7500},
            {"account_id": 13, "amount_pence": -7500},
            {"account_id": 11, "amount_pence": -5001},
            {"account_id": 12, "amount_pence": 10000},
            {},  # Safe redaction
            {"account_id": 11, "amount_pence": -7500, "config_entry_id": "other"},
            {"account_id": 11, "amount_pence": -7500, "event_type": "transaction.settled"},
        ], 1):
            hass.bus.async_fire("family_finance_banking_event",
                                {"config_entry_id": entry.entry_id, "seq": seq,
                                 "event_type": "transaction.imported", "entity_kind": "transaction",
                                 "entity_id": seq, **extra})
            await hass.async_block_till_done()
        assert seen_all == [1, 2, 3, 4, 5, 6]
        assert seen_selected == [1, 2]
