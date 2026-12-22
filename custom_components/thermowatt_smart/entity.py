"""Base entity shared by all Thermowatt Smart platforms."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator
from .api import ThermowattApiError, ThermowattRateLimitError
from .const import (
    CMD_FAMILIES,
    CMD_ON_BIT,
    DEFAULT_ELEMENT_KW,
    DOMAIN,
    MAX_ELEMENT_KW,
    MIN_ELEMENT_KW,
    REMOTE_CONTROL_BIT,
)

_LOGGER = logging.getLogger(__name__)


def as_int(value: Any) -> int | None:
    """The API sends every value as a string ("38"); convert, or None."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):  # "inf" can't be an int
        return None


def as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def minutes_until(day: date) -> int:
    """Whole minutes from now until the start of `day` in Home Assistant's time zone."""
    start = dt_util.start_of_local_day(day)
    return max(0, int((start - dt_util.now()).total_seconds() // 60))


def valid_element_kw(value: Any) -> float:
    """The saved element power if it is in range, else the default.

    Older versions accepted any number; zero or a negative value would make
    the energy total stand still or go down.
    """
    kw = as_float(value)
    if kw is None or not MIN_ELEMENT_KW <= kw <= MAX_ELEMENT_KW:
        return DEFAULT_ELEMENT_KW
    return kw


def decode_mode(cmd: Any) -> str | None:
    """Cmd bit field -> HA operation mode; None if unknown (never guessed).

    9 -> manual, 3 -> eco, 17 -> auto, 65 -> holiday; any known family with
    the on bit cleared (8, 16, 64, 2) -> off.
    """
    value = as_int(cmd)
    if value is None:
        return None
    family = CMD_FAMILIES.get(value & ~CMD_ON_BIT)
    if family is None:
        return None
    return family if value & CMD_ON_BIT else "off"


def heater_device(coordinator: ThermowattCoordinator, serial: str) -> DeviceInfo:
    """The device page for one heater, with firmware from its first reading."""
    reading = (coordinator.data or {}).get(serial, {})
    wifi = reading.get("Wifi_SW_Version")
    return DeviceInfo(
        name=coordinator.devices[serial],
        serial_number=serial,
        identifiers={(DOMAIN, serial)},  # keyed by serial: never change it
        manufacturer="Thermowatt",
        model="Smart water heater",
        model_id=coordinator.device_types.get(serial),
        sw_version=reading.get("Tmec_SW_Version"),
        hw_version=None if not wifi else f"Wi-Fi module {wifi}",
    )


class ThermowattEntity(CoordinatorEntity[ThermowattCoordinator]):
    """One entity of one heater. Status comes from the shared /status poll."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: ThermowattCoordinator, serial: str, key: str | None) -> None:
        super().__init__(coordinator)
        self._serial = serial
        if key is not None:
            self._attr_unique_id = f"thermowatt_{serial}_{key}"
        self._attr_device_info = heater_device(coordinator, serial)

    @property
    def status(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._serial, {})

    @property
    def offline(self) -> bool:
        """The cloud reports this heater as not connected (Wi-Fi down)."""
        return self._serial in self.coordinator.offline

    @property
    def available(self) -> bool:
        # An offline or unreadable heater's last reading is stale; don't show it as current.
        return super().available and self.coordinator.has_reading(self._serial)

    def _already(self, fields: tuple[str, ...], shows_it: bool) -> bool:
        """True if the heater already shows what a command asks for, and that's current.

        Then the command is skipped: nothing is sent, nothing to spend quota on.
        """
        return shows_it and self.coordinator.state_is_current(self._serial, fields)

    async def _async_command(self, command: Callable[[], Awaitable[None]]) -> None:
        """Run a command (check, send, show) alone for its heater, and to its end.

        An automation can be stopped while its request is on the way (restart
        mode). The request can't be taken back, so the command finishes in a
        task of its own, and the next one waits for it and sees its result.
        One that hasn't started yet is dropped.
        """
        abandoned = False

        async def run() -> None:
            async with self.coordinator.command_lock(self._serial):
                if not abandoned:
                    await command()

        def log_result(task: asyncio.Task) -> None:
            if not task.cancelled() and (err := task.exception()):
                _LOGGER.debug("A command whose automation was stopped failed: %s", err)

        task = self.coordinator.config_entry.async_create_task(self.hass, run(), f"{DOMAIN} command")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            abandoned = True
            task.add_done_callback(log_result)
            raise

    async def _async_send(self, func, *args) -> None:
        """Send one request of a command (see _async_command); errors raise."""
        flags = as_int(self.status.get("WaterHeaterSts"))
        if flags is not None and not flags & REMOTE_CONTROL_BIT:
            # The knob isn't in its Wi-Fi position: the heater ignores remote
            # commands (the app refuses them too). Nothing is sent. Without
            # the field the command goes ahead, as before.
            raise HomeAssistantError(
                "This heater is in read-only mode: the knob on its thermostat "
                "isn't in the Wi-Fi (OPK) position, so it can't be controlled "
                "remotely. Turn the knob to Wi-Fi and try again after the next "
                "status update."
            )
        if self.coordinator.rate_limited:
            # Don't spend more of an exhausted quota; nothing is queued.
            raise HomeAssistantError(
                "Thermowatt is rate limiting this account; commands are paused "
                "until a status poll succeeds again. Try later or use the app."
            )
        try:
            await self.hass.async_add_executor_job(func, *args)
        except ThermowattRateLimitError as err:
            self.coordinator.async_note_rate_limit(err)
            raise HomeAssistantError(f"Thermowatt command failed: {err}") from err
        except ThermowattApiError as err:
            self.coordinator.async_command_failed(self._serial)
            raise HomeAssistantError(f"Thermowatt command failed: {err}") from err
        finally:
            self.coordinator.async_after_requests()
        # No status poll here: right after a command the cloud still reports
        # the old state, so a poll would cost a request and show stale values.
        # A scheduled poll landing in that gap is handled by the coordinator's
        # hold (_async_show_commanded).

    @callback
    def _async_show_commanded(self, changes: dict[str, str], replace: bool = False) -> None:
        """Show an accepted command now instead of after the next poll.

        Patches this heater's last /status in place (values as strings, like
        the API) and asks the coordinator to hold these values: a poll in
        the next few seconds still gets the pre-command state from the
        cloud and must not undo them. Once the hold expires, polls show what
        the heater reports, so a command it didn't apply is corrected then.
        """
        status = self.status
        if not status:
            return
        self.coordinator.async_hold_commanded(self._serial, changes, replace=replace)
        status.update(changes)
        # Every entity of the heater shows it (the water heater's mode after
        # a holiday date, the Heating sensor after off), not just this one.
        self.coordinator.async_update_listeners()
