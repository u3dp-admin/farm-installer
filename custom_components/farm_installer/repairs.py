"""«Нужен перезапуск» after an install: the restart happens only on a person's click."""

from __future__ import annotations

from typing import Any

try:
    import probatio as vol
except ImportError:  # pragma: no cover
    import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, RESTART_ISSUE


class RestartFlow(RepairsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return await self.async_step_confirm_restart()

    async def async_step_confirm_restart(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            await self.hass.services.async_call("homeassistant", "restart")
            return self.async_create_entry(data={})
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        version = (issue.translation_placeholders or {}).get("version", "") if issue else ""
        return self.async_show_form(
            step_id="confirm_restart",
            data_schema=vol.Schema({}),
            description_placeholders={"version": version},
        )


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict | None) -> RepairsFlow:
    return RestartFlow()
