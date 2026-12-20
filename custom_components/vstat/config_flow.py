"""Config flow for the V-Stat integration."""

from __future__ import annotations

import secrets
from typing import Any

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult

from .const import CONF_WEBHOOK_ID, DOMAIN


class VStatConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for V-Stat."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")

        if user_input is None:
            return self.async_show_form(step_id="user")

        webhook_id = secrets.token_hex(24)
        await self.async_set_unique_id(webhook_id)
        return self.async_create_entry(
            title="V-Stat Gateway",
            data={CONF_WEBHOOK_ID: webhook_id},
        )
