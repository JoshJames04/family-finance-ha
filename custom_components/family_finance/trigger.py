"""Threshold triggers for opted-in financial metrics, scoped to a single entry."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal

import voluptuous as vol
from homeassistant.const import CONF_PLATFORM
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import FamilyFinanceCoordinator
from .items import selected_items

TRIGGER_SCHEMA = cv.TRIGGER_BASE_SCHEMA.extend({
    vol.Required(CONF_PLATFORM): DOMAIN,
    vol.Required("entry_id"): cv.string,
    vol.Required("family"): vol.In(("bills", "accounts", "goals")),
    vol.Optional("entities", default=[]): cv.entity_ids,
    vol.Required("threshold"): vol.Coerce(float),
})


async def async_attach_trigger(
    hass: HomeAssistant, config: ConfigType, action: TriggerActionType, trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Compare successive authorised samples without treating unavailable as zero."""
    entry_id = config["entry_id"]
    family = config["family"]
    threshold = Decimal(str(config["threshold"]))
    selected = set(config["entities"])
    previous: dict[str, Decimal] = {}
    registry = er.async_get(hass)
    job = HassJob(action, f"Family Finance {family} threshold")
    entry = hass.config_entries.async_get_entry(entry_id)
    # Persist only range membership for an opaque local source ID. A restart
    # can then recognise a crossing without storing amounts or display names.
    this = (trigger_info.get("variables") or {}).get("this") or {}
    owner = (this.get("attributes") or {}).get("id") or this.get("entity_id") or trigger_info["name"]
    identity = [owner, trigger_info["trigger_data"]["id"], trigger_info["trigger_data"]["idx"],
                family, str(threshold), sorted(selected)]
    rule = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    # A normal detach removes this rule's checkpoint. Only a surviving
    # checkpoint needs restoration; this also works on HA versions that no
    # longer provide home_assistant_start in the trigger information.
    restored = dict(entry.data.get("metric_threshold_states", {}).get(rule, {})) if entry else {}

    def remember(flags: dict[str, bool] | None) -> None:
        if entry is None or hass.config_entries.async_get_entry(entry_id) is not entry:
            return
        saved = dict(entry.data.get("metric_threshold_states", {}))
        if saved.get(rule) == flags:
            return
        if flags is None:
            saved.pop(rule, None)
        else:
            saved[rule] = flags
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "metric_threshold_states": saved},
        )

    def inside(value: Decimal) -> bool:
        if family == "bills":
            return 0 <= value <= threshold
        if family == "goals":
            return value >= threshold
        return value < threshold

    @callback
    def observe(coordinator: FamilyFinanceCoordinator) -> None:
        current = {}
        items = (coordinator.data or {}).get("items", [])
        for item in selected_items(items, coordinator.options_snapshot):
            if item["family"] != family or item.get("value") is None:
                continue
            key = str(item["id"])
            value = Decimal(str(item["value"]))
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry_id}_{family}_{key}")
            if not entity_id:
                # Dynamic sensors enter the registry asynchronously on their
                # first discovery. Keep their starting value for an All rule.
                if not selected:
                    current[key] = value
                continue
            if selected and entity_id not in selected:
                continue
            entity = registry.async_get(entity_id)
            if not entity or entity.disabled:
                continue
            current[key] = value
            old = previous.get(key)
            was_inside = inside(old) if old is not None else restored.get(key)
            if was_inside is not False or not inside(value):
                continue
            hass.async_run_hass_job(job, {"trigger": {
                **trigger_info["trigger_data"], "platform": DOMAIN, "config_entry_id": entry_id,
                "entity_id": entity_id, "item_id": key, "name": item["name"], "family": family,
                "from_value": float(old) if old is not None else None,
                "to_value": float(value), "threshold": float(threshold),
            }})
        previous.clear()
        previous.update(current)
        restored.clear()
        remember({key: inside(value) for key, value in current.items()} or None)

    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is not None and coordinator.events_ready and coordinator.last_update_success:
        observe(coordinator)
    unsubscribe = async_dispatcher_connect(hass, f"{DOMAIN}_metrics_{entry_id}", observe)

    @callback
    def remove() -> None:
        unsubscribe()
        if not hass.is_stopping:
            remember(None)

    return remove
