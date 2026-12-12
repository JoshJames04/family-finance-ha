"""Config-flow tests (issue #100): UI-driven setup, error mapping,
duplicate prevention."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.family_finance.api import (
    FamilyFinanceAuthError,
    FamilyFinanceClient,
    FamilyFinanceError,
)
from custom_components.family_finance.const import (
    CONF_URL,
    DOMAIN,
)

VALID = {
    "url": "http://family-finance.local:8099",
    "household_id": 1,
}


@pytest.mark.parametrize("method", ["get", "post"])
async def test_client_rejects_redirect_without_forwarding_service_token(method: str) -> None:
    session = MagicMock()
    request = getattr(session, method)
    request.return_value.__aenter__.return_value.status = 307
    client = FamilyFinanceClient(session, {**VALID, "token": "test-token"})

    with pytest.raises(FamilyFinanceError, match="HTTP 307"):
        if method == "get":
            await client.async_validate()
        else:
            await client.async_add_transaction(1, date(2026, 12, 12), -100, "Example")

    assert request.call_args.kwargs["allow_redirects"] is False


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_form_shown(hass: HomeAssistant) -> None:
    result = await _start(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_entry_created_on_valid_connection(
    hass: HomeAssistant,
    mock_api: AsyncMock,
) -> None:
    result = await _start(hass)
    with patch(
        "custom_components.family_finance.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_URL] == VALID[CONF_URL]
    mock_api.validate.assert_awaited_once()  # type: ignore[attr-defined]


async def test_cannot_connect_maps_to_form_error(
    hass: HomeAssistant,
    mock_api: AsyncMock,
) -> None:
    mock_api.validate.side_effect = FamilyFinanceError("down")  # type: ignore[attr-defined]
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_invalid_auth_maps_to_form_error(
    hass: HomeAssistant,
    mock_api: AsyncMock,
) -> None:
    mock_api.validate.side_effect = FamilyFinanceAuthError("401")  # type: ignore[attr-defined]
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_same_household_twice_aborts(
    hass: HomeAssistant,
    mock_api: AsyncMock,
) -> None:
    result = await _start(hass)
    with patch(
        "custom_components.family_finance.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    again = await _start(hass)
    again = await hass.config_entries.flow.async_configure(again["flow_id"], VALID)
    assert again["type"] == FlowResultType.ABORT
    assert again["reason"] == "already_configured"


async def test_service_token_reauthentication_updates_entry(hass, mock_api):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, data={**VALID, "token": "old"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    assert result["step_id"] == "reauth_confirm"
    with patch("custom_components.family_finance.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": "new"})
    assert result["reason"] == "reauth_successful"
    assert entry.data["token"] == "new"
