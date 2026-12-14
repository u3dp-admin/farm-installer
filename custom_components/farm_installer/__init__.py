"""Установщик Farm: lays out Farm from the release source with the farm's key.

The integration only downloads, checks (sha256) and lays out releases; it has
no Farm code. Its config entry keeps the release addresses and the key for the
Farm updater.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN  # noqa: F401


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Nothing runs in the background: the entry only stores the settings."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True
