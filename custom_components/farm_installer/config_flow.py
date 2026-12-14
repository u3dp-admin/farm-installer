"""Wizard «Установщик U3DP FARM»: addresses + key → access check → channel → install."""

from __future__ import annotations

import logging
from typing import Any

try:  # Home Assistant 2026.x validates with probatio
    import probatio as vol
except ImportError:  # pragma: no cover - older cores
    import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CHANNEL_EARLY,
    CHANNEL_STABLE,
    CONF_CHANNEL,
    CONF_FALLBACK,
    CONF_INSTALLED,
    CONF_INSTALLED_FROM,
    CONF_KEY,
    CONF_SOURCE,
    DEFAULT_SOURCE,
    DOMAIN,
    RESTART_ISSUE,
    TITLE,
)
from .core import download_and_install, find
from .layout import LayoutError
from .source import Release, Source, SourceError, check_key_format, clean_key, pick_release

_LOGGER = logging.getLogger(__name__)


def _addr_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_SOURCE, default=defaults.get(CONF_SOURCE, DEFAULT_SOURCE)): str,
            vol.Optional(CONF_FALLBACK, default=defaults.get(CONF_FALLBACK, "")): str,
            vol.Optional(CONF_KEY, default=""): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
            ),
        }
    )


def _channel_schema(default: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CHANNEL, default=default): SelectSelector(
                SelectSelectorConfig(
                    options=[CHANNEL_STABLE, CHANNEL_EARLY],
                    mode=SelectSelectorMode.LIST,
                    translation_key="channel",
                )
            )
        }
    )


async def _check_access(hass, data: dict[str, Any]) -> tuple[Source, list[Release]]:
    """List releases at the main address, else the fallback; raise the main refusal."""
    session = async_get_clientsession(hass)
    key = clean_key(data.get(CONF_KEY))
    check_key_format(key)
    first: SourceError | None = None
    for address in (data[CONF_SOURCE], data.get(CONF_FALLBACK) or ""):
        if not address.strip():
            continue
        try:
            src = Source(session, address, key)
            return src, await src.releases()
        except SourceError as err:
            _LOGGER.info("Адрес выпусков %s: %s", address, err)
            first = first or err
    raise first or SourceError("bad_address")


def _error_key(err: SourceError, key: str) -> str:
    if err.code == "no_access" and not key:
        return "no_key"
    return err.code


def _versions(releases: list[Release]) -> dict[str, str]:
    out = {}
    for ch in (CHANNEL_STABLE, CHANNEL_EARLY):
        try:
            out[ch] = pick_release(releases, ch).version
        except SourceError:
            out[ch] = "—"
    return out


class FarmInstallerFlow(ConfigFlow, domain=DOMAIN):
    """The wizard."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._releases: list[Release] = []
        self._task = None
        self._result: dict[str, Any] | None = None
        self._failure = ""
        self._answered = ""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> FarmInstallerOptions:
        return FarmInstallerOptions()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_SOURCE: user_input[CONF_SOURCE].strip(),
                CONF_FALLBACK: (user_input.get(CONF_FALLBACK) or "").strip(),
                CONF_KEY: clean_key(user_input.get(CONF_KEY)),
            }
            try:
                src, self._releases = await _check_access(self.hass, data)
            except SourceError as err:
                errors["base"] = _error_key(err, data[CONF_KEY])
            else:
                if not self._releases:
                    errors["base"] = "no_release"
                else:
                    self._data = data
                    self._answered = src.address  # the install starts there, not at a dead main address
                    return await self.async_step_channel()
            user_input = {k: v for k, v in user_input.items() if k != CONF_KEY}
        return self.async_show_form(
            step_id="user",
            data_schema=_addr_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_channel(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        versions = _versions(self._releases)
        if user_input is not None:
            channel = user_input[CONF_CHANNEL]
            if versions.get(channel, "—") == "—":
                errors["base"] = "no_release"
            else:
                self._data[CONF_CHANNEL] = channel
                return await self.async_step_install()
        return self.async_show_form(
            step_id="channel",
            data_schema=_channel_schema(CHANNEL_STABLE if versions[CHANNEL_STABLE] != "—" else CHANNEL_EARLY),
            errors=errors,
            description_placeholders={
                "source": self._answered,
                "stable": versions[CHANNEL_STABLE],
                "early": versions[CHANNEL_EARLY],
            },
        )

    async def async_step_install(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._install())
        if not self._task.done():
            return self.async_show_progress(
                step_id="install",
                progress_action="install",
                progress_task=self._task,
            )
        return self.async_show_progress_done(
            next_step_id="done" if self._result is not None else "failed"
        )

    async def _install(self) -> None:
        session = async_get_clientsession(self.hass)
        d = self._data
        try:
            others = [a for a in (d[CONF_SOURCE], d[CONF_FALLBACK]) if a and a != self._answered]
            src, release = await find(session, self._answered, others[0] if others else "", d[CONF_KEY], d[CONF_CHANNEL])
            self._result = await download_and_install(
                src, release, self.hass.config.config_dir, HA_VERSION
            )
        except (SourceError, LayoutError) as err:
            _LOGGER.warning("Установка Farm не выполнена: %s", err)
            self._failure = _error_key(err, d[CONF_KEY]) if isinstance(err, SourceError) else err.code
        except Exception:  # noqa: BLE001 - the wizard must tell, not hang
            _LOGGER.exception("Установка Farm: сбой")
            self._failure = "install_failed"

    async def async_step_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_abort(reason=self._failure or "install_failed")

    async def async_step_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._result is not None
        version = self._result["version"]
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            RESTART_ISSUE,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=RESTART_ISSUE,
            translation_placeholders={"version": version},
        )
        return self.async_create_entry(
            title=TITLE,
            data={
                **self._data,
                CONF_INSTALLED: version,
                CONF_INSTALLED_FROM: self._result["from"],
            },
            description_placeholders={"version": version},
        )


class FarmInstallerOptions(OptionsFlow):
    """Change the addresses, the key or the channel (e.g. a new key after a revoke)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.config_entry
        if user_input is not None:
            data = {
                CONF_SOURCE: user_input[CONF_SOURCE].strip(),
                CONF_FALLBACK: (user_input.get(CONF_FALLBACK) or "").strip(),
                # An empty field keeps the stored key
                CONF_KEY: clean_key(user_input.get(CONF_KEY)) or entry.data.get(CONF_KEY, ""),
                CONF_CHANNEL: user_input[CONF_CHANNEL],
            }
            try:
                await _check_access(self.hass, data)
            except SourceError as err:
                errors["base"] = _error_key(err, data[CONF_KEY])
            else:
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, **data}, title=TITLE)
                return self.async_create_entry(data={})
        defaults = {**entry.data, **(user_input or {})}
        schema = _addr_schema(defaults).extend(_channel_schema(defaults.get(CONF_CHANNEL, CHANNEL_STABLE)).schema)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
