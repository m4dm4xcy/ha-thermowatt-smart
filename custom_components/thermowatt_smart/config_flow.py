"""Config flow for Thermowatt Smart."""
from __future__ import annotations

from collections.abc import Mapping
import uuid
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .api import ThermowattApiError, ThermowattAuthError, ThermowattClient, ThermowattRateLimitError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_VERSION,
    CONF_DEVICE_UUID,
    CONF_DEVICES,
    CONF_DEVICES_READ,
    CONF_ELEMENT_KW,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    DEFAULT_APP_VERSION,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_ELEMENT_KW,
    MAX_POLL_INTERVAL,
    MIN_ELEMENT_KW,
    MIN_POLL_INTERVAL,
)
from .entity import valid_element_kw

# Masked input, so the password isn't shown while it is typed.
_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _account_schema(*, email: str | None = None, ask_email: bool = True,
                    app_version: str = DEFAULT_APP_VERSION) -> vol.Schema:
    """The sign-in form: email (unless it is fixed), password, app version.

    The password field is masked and never gets a default: it is typed
    every time.
    """
    fields: dict[Any, Any] = {}
    if ask_email:
        key = vol.Required(CONF_EMAIL) if email is None else vol.Required(CONF_EMAIL, default=email)
        fields[key] = str
    fields[vol.Required(CONF_PASSWORD)] = _PASSWORD_SELECTOR
    fields[vol.Optional(CONF_APP_VERSION, default=app_version)] = str
    return vol.Schema(fields)


async def _login(
    hass: HomeAssistant,
    email: str,
    password: str,
    app_version: str,
    device_uuid: str,
    serials: list[str] | None = None,
) -> dict[str, str]:
    """Do one real login. Returns the token fields to store. Raises on failure.

    With `serials` (a list), also fetches the account's heaters (one
    /user-info request) and fills the list with their serial numbers.
    """
    client = ThermowattClient(email, password, device_uuid, app_version)

    def _run() -> None:
        client.login()
        if serials is not None:
            serials.extend(d["seriale"] for d in client.list_devices() if d.get("seriale"))

    try:
        await hass.async_add_executor_job(_run)
    finally:
        await hass.async_add_executor_job(client.session.close)
    access, refresh = client.tokens
    return {CONF_ACCESS_TOKEN: access, CONF_REFRESH_TOKEN: refresh}


def _error_key(err: Exception) -> str:
    if isinstance(err, ThermowattRateLimitError):
        return "rate_limited"
    if isinstance(err, ThermowattAuthError):
        return "invalid_auth"
    if isinstance(err, ThermowattApiError):
        return "cannot_connect"
    return "unknown"


class ThermowattConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Adding an account, signing in again, and switching accounts."""

    VERSION = 1  # entry data layout; bump only with a migration

    def _update_and_finish(self, entry: config_entries.ConfigEntry, reason: str, **changes: Any):
        """Save the new account details and end the flow, reloading the entry.

        A loaded entry has this integration's update listener, which reloads
        it on such a change; Home Assistant 2026.12 requires leaving the
        reload to it. An entry that never loaded has no listener, so Home
        Assistant reloads it here.
        """
        if entry.update_listeners:
            self.hass.config_entries.async_update_entry(entry, **changes)
            return self.async_abort(reason=reason)
        return self.async_update_reload_and_abort(entry, reason=reason, **changes)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> ThermowattOptionsFlow:
        return ThermowattOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Add an account: one login, and its session is kept for setup."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_account_schema())

        email = user_input[CONF_EMAIL].strip()
        await self.async_set_unique_id(email.lower())
        self._abort_if_unique_id_configured()
        # A new install ID for this entry; reauth and reconfigure keep it.
        install_id = f"{uuid.uuid4()}"
        try:
            tokens = await _login(
                self.hass, email, user_input[CONF_PASSWORD], user_input[CONF_APP_VERSION], install_id
            )
        except Exception as err:  # noqa: BLE001
            return self.async_show_form(
                step_id="user", data_schema=_account_schema(), errors={"base": _error_key(err)}
            )
        # Only the session tokens are kept, never the password (Home
        # Assistant stores entries as plain JSON, backups included). Setup
        # then uses this session instead of logging in a second time.
        entry_data = {CONF_EMAIL: email, CONF_APP_VERSION: user_input[CONF_APP_VERSION]}
        entry_data[CONF_DEVICE_UUID] = install_id
        entry_data.update(tokens)
        return self.async_create_entry(title=email, data=entry_data)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]):
        """Triggered when the session can't be refreshed or the account is rate limited."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        entry = self._get_reauth_entry()
        errors = {}
        if user_input:
            app_version = user_input.get(CONF_APP_VERSION, entry.data[CONF_APP_VERSION])
            try:
                tokens = await _login(
                    self.hass,
                    entry.data[CONF_EMAIL],
                    user_input[CONF_PASSWORD],
                    app_version,
                    # Keep the same device id so the account doesn't
                    # accumulate a new "phone" on every reauth.
                    entry.data[CONF_DEVICE_UUID],
                )
            except Exception as err:  # noqa: BLE001
                errors["base"] = _error_key(err)
            else:
                # Without the list's date the reload reads the heater list again.
                data = {k: v for k, v in entry.data.items() if k not in (CONF_PASSWORD, CONF_DEVICES_READ)}
                return self._update_and_finish(
                    entry,
                    "reauth_successful",
                    data={**data, CONF_APP_VERSION: app_version, **tokens},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_account_schema(
                ask_email=False, app_version=entry.data.get(CONF_APP_VERSION, DEFAULT_APP_VERSION)
            ),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )


    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Sign in with another account (or a new password) in place.

        Keeps the entry, so entities, names, areas, options and the energy
        total stay. The new account must have at least one of the heaters
        already set up: entities are tied to the heater's serial number.
        """
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input:
            email = user_input[CONF_EMAIL].strip()
            unique_id = email.lower()
            if unique_id != entry.unique_id:
                await self.async_set_unique_id(unique_id)
                # Another entry already uses this account.
                self._abort_if_unique_id_configured()
            serials: list[str] = []
            try:
                tokens = await _login(
                    self.hass,
                    email,
                    user_input[CONF_PASSWORD],
                    user_input[CONF_APP_VERSION],
                    # Same device id: this is still the same Home Assistant.
                    entry.data[CONF_DEVICE_UUID],
                    serials,
                )
            except Exception as err:  # noqa: BLE001
                errors["base"] = _error_key(err)
            else:
                current = {d.get("seriale") for d in entry.data.get(CONF_DEVICES, [])}
                if current and not current & set(serials):
                    errors["base"] = "heater_not_shared"
                else:
                    data = {k: v for k, v in entry.data.items() if k not in (CONF_PASSWORD, CONF_DEVICES_READ)}
                    return self._update_and_finish(
                        entry,
                        "reconfigure_successful",
                        unique_id=unique_id,
                        title=email,
                        data={
                            **data,
                            CONF_EMAIL: email,
                            CONF_APP_VERSION: user_input[CONF_APP_VERSION],
                            **tokens,
                        },
                    )

        defaults = user_input or {}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_account_schema(
                email=defaults.get(CONF_EMAIL, entry.data[CONF_EMAIL]),
                app_version=defaults.get(
                    CONF_APP_VERSION, entry.data.get(CONF_APP_VERSION, DEFAULT_APP_VERSION)
                ),
            ),
            errors=errors,
        )


class ThermowattOptionsFlow(config_entries.OptionsFlow):
    """Element power rating (energy estimate) and poll interval."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """One form; saving it reloads the entry through its update listener."""
        if user_input is None:
            # `self.config_entry` only exists on options flows from HA 2024.12;
            # the handler is the entry ID in every supported version.
            entry = self.hass.config_entries.async_get_entry(self.handler)
            current = dict(entry.options) if entry else {}
            element_kw = valid_element_kw(current.get(CONF_ELEMENT_KW))
            # Older versions allowed shorter intervals; start the form at the
            # interval actually in use so it can be saved unchanged.
            interval = max(current.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL), MIN_POLL_INTERVAL)
            interval_range = vol.Range(min=MIN_POLL_INTERVAL, max=MAX_POLL_INTERVAL)
            kw_range = vol.Range(min=MIN_ELEMENT_KW, max=MAX_ELEMENT_KW)
            form = vol.Schema({
                vol.Required(CONF_ELEMENT_KW, default=element_kw): vol.All(vol.Coerce(float), kw_range),
                vol.Required(CONF_POLL_INTERVAL, default=interval): vol.All(vol.Coerce(int), interval_range),
            })
            return self.async_show_form(step_id="init", data_schema=form)
        return self.async_create_entry(title="", data=user_input)
