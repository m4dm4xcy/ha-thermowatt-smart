"""Water heater platform for Thermowatt Smart."""
from __future__ import annotations

import math
from typing import Any

from homeassistant.components.water_heater import (
    ATTR_OPERATION_MODE,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThermowattCoordinator
from .api import ThermowattApiError
from .const import CMD_FAMILIES, CMD_ON_BIT, DOMAIN, MAX_TEMP, MIN_TEMP, OPERATION_MODES, REMOTE_CONTROL_BIT
from .entity import ThermowattEntity, as_float, as_int, decode_mode

# Heater types without boost: the app only offers boost for some types, and
# a "TMEC" heater's settings report no boost temperature or duration.
NO_BOOST_TYPES = {"TMEC"}

# Mode -> Cmd value with the on bit set (the inverse of decode_mode).
MODE_CMD = {mode: family | CMD_ON_BIT for family, mode in CMD_FAMILIES.items()}


# Extra /status fields shown as attributes. Meanings confirmed against the
# app where noted; the others are best guesses from observed values. T_dsrd
# is the target temperature itself and TimeRemaining has its own sensor, so
# neither is repeated here.
EXTRA_ATTRIBUTES = {
    # The temperature manual mode uses (confirmed: changes with /manual).
    "manual_setpoint": "T_SetPoint",
    # The schedule's temperature for its scheduled hours in auto (its
    # highest value; confirmed against /auto/raw-temperatures).
    "scheduled_temperature": "Tmsch",
    "boost_temperature": "TBoost",
    "frost_protection_temperature": "T_set_off",
    "demand_response_status": "Drm_status",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(ThermowattWaterHeater(coordinator, serial) for serial in coordinator.devices)


# Home Assistant 2026.11 renamed the water heater temperature properties to
# native_* and deprecated the old names (removed in 2027.11). Older versions
# only read the old names, so on those we add them as aliases. Defining the
# old names on 2026.11+ is what triggers the deprecation warning, so the
# aliases are only mixed in when the base class has no native_* support.
NATIVE_TEMPERATURES = hasattr(WaterHeaterEntity, "native_current_temperature")


class _LegacyTemperatureNames:
    """Old property names for Home Assistant < 2026.11."""

    @property
    def temperature_unit(self) -> str:
        return self.native_temperature_unit

    @property
    def current_temperature(self) -> float | None:
        return self.native_current_temperature

    @property
    def target_temperature(self) -> float | None:
        return self.native_target_temperature


_COMPAT_BASES: tuple[type, ...] = () if NATIVE_TEMPERATURES else (_LegacyTemperatureNames,)

# The heater takes whole degrees. Without a step the frontend offers 0.5 °C
# steps, so a press could ask for 44.5. Newer Home Assistant versions
# report target_temperature_step themselves (2026.2 does, 2024.11 doesn't);
# on older ones the entity adds the same attribute, which the frontend reads.
TEMPERATURE_STEP = 1
NATIVE_STEP = hasattr(WaterHeaterEntity, "target_temperature_step")


def whole_degrees(value: Any) -> int:
    """Round to whole degrees, halves up (44.5 -> 45; Python's round gives 44)."""
    return math.floor(float(value) + 0.5)


class ThermowattWaterHeater(*_COMPAT_BASES, ThermowattEntity, WaterHeaterEntity):
    """The heater itself: water temperature, mode, and the manual setpoint."""

    _attr_name = None  # takes the device name
    # Names for all five modes (translations/en.json). HA only translates its
    # own modes (off, eco); without this manual/auto/holiday show raw.
    _attr_translation_key = "heater"
    _attr_operation_list = OPERATION_MODES
    _attr_target_temperature_step = TEMPERATURE_STEP

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, key=None)
        # Kept from earlier versions so existing entities keep their history.
        self._attr_unique_id = f"thermowatt_{serial}"
        # The heater's own manual setpoint from the reading setup already
        # fetched; None if it hasn't reported one (never a guessed value).
        self._manual_setpoint: int | None = as_int(self.status.get("T_SetPoint"))

    @property
    def native_temperature_unit(self) -> str:
        return UnitOfTemperature.CELSIUS

    @property
    def min_temp(self) -> float:
        """The heater reports its own limits; fall back if it doesn't."""
        return as_int(self.status.get("T_set_min")) or MIN_TEMP

    @property
    def max_temp(self) -> float:
        return as_int(self.status.get("T_set_max")) or MAX_TEMP

    @property
    def native_current_temperature(self) -> float | None:
        return as_float(self.status.get("T_Avg"))

    @property
    def native_target_temperature(self) -> float | None:
        """What the heater is aiming for now, in every mode (T_dsrd).

        In auto that follows the schedule, so it can differ from the manual
        setpoint. Falls back to T_SetPoint if the heater doesn't report it.
        """
        desired = as_float(self.status.get("T_dsrd"))
        return desired if desired is not None else as_float(self.status.get("T_SetPoint"))

    @property
    def supported_features(self) -> WaterHeaterEntityFeature:
        """Mode and temperature, in every mode.

        Home Assistant 2026.2+ only passes water_heater.set_temperature to
        entities that advertise TARGET_TEMPERATURE, so it is advertised even
        outside manual: set_temperature with operation_mode "manual" must
        reach the heater while it is off or in auto. The temperature itself
        is still only set in manual (async_set_temperature refuses
        otherwise), so the heater never leaves its schedule unasked.
        """
        return WaterHeaterEntityFeature.OPERATION_MODE | WaterHeaterEntityFeature.TARGET_TEMPERATURE

    @property
    def current_operation(self) -> str | None:
        return decode_mode(self.status.get("Cmd"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = {
            name: as_float(self.status.get(field))
            for name, field in EXTRA_ATTRIBUTES.items()
            if self.status.get(field) is not None and self._applies(name)
        }
        if not NATIVE_STEP:
            attributes["target_temp_step"] = TEMPERATURE_STEP
        return attributes

    def _applies(self, attribute: str) -> bool:
        """Whether an attribute means anything for this heater (shown when unsure)."""
        if attribute == "boost_temperature":
            return self.coordinator.device_types.get(self._serial) not in NO_BOOST_TYPES
        if attribute == "demand_response_status":
            return self.coordinator.drm_visible.get(self._serial) is not False
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        # Remember the last real setpoint so switching back to "manual"
        # restores it. Done here rather than in a property getter.
        setpoint = as_int(self.status.get("T_SetPoint"))
        if setpoint is not None:
            self._manual_setpoint = setpoint
        super()._handle_coordinator_update()

    async def _async_send(self, func, *args) -> None:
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
        except ThermowattApiError as err:
            raise HomeAssistantError(f"Thermowatt command failed: {err}") from err
        finally:
            self.coordinator.async_save_request_log()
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
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the manual setpoint, switching to manual in the same request.

        With operation_mode "manual" (or already in manual) this is one POST
        /manual carrying the new setpoint, which also turns the heater on in
        manual: no request with the old setpoint first. Without a mode and
        outside manual it is refused, so the heater never leaves its
        schedule unasked; other modes have no settable temperature.
        """
        asked = float(kwargs[ATTR_TEMPERATURE])
        mode = kwargs.get(ATTR_OPERATION_MODE)
        if mode is not None and mode != "manual":
            raise ServiceValidationError(
                f"The temperature can only be set in manual mode, not {mode!r}. "
                "Use operation_mode: manual, or set_operation_mode for other modes."
            )
        if mode is None and self.current_operation != "manual":
            raise ServiceValidationError(
                "The temperature can only be set in manual mode: setting it "
                "switches the heater to manual. Switch to manual first, or "
                "add operation_mode: manual to do both in one step."
            )
        # The value asked for is checked, before rounding, so the error names
        # it (70.5 with a 70 °C maximum, not 71). False for NaN too.
        if not self.min_temp <= asked <= self.max_temp:
            raise ServiceValidationError(
                f"{asked:g} °C is outside this heater's range "
                f"({self.min_temp:g}-{self.max_temp:g} °C)"
            )
        # The limits are whole degrees, so rounding stays inside them.
        temp = whole_degrees(asked)
        await self._async_send(self.coordinator.client.set_temperature, self._serial, temp)
        self._manual_setpoint = temp
        self._async_show_commanded(
            {"Cmd": str(MODE_CMD["manual"]), "T_SetPoint": str(temp), "T_dsrd": str(temp)}
        )

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        setpoint = self._manual_setpoint
        if operation_mode == "manual" and setpoint is None:
            # Manual needs a temperature; don't send a made-up one.
            raise ServiceValidationError(
                "The heater hasn't reported its manual setpoint yet, so manual "
                "mode can't be chosen here. Wait for the next status update or "
                "switch to manual in the app."
            )
        await self._async_send(
            self.coordinator.client.set_mode, self._serial, operation_mode, setpoint
        )
        if operation_mode == "manual":
            self._async_show_commanded(
                {"Cmd": str(MODE_CMD["manual"]), "T_SetPoint": str(setpoint), "T_dsrd": str(setpoint)}
            )
        elif operation_mode in MODE_CMD:
            # The target in eco/auto/holiday comes from the heater; leave it
            # until the next poll.
            self._async_show_commanded({"Cmd": str(MODE_CMD[operation_mode])}, replace=True)
        elif operation_mode == "off":
            # Off = the current family with the on bit cleared. If the current
            # Cmd is unknown, don't guess; the next poll shows it.
            cmd = as_int(self.status.get("Cmd"))
            if cmd is not None and (cmd & ~CMD_ON_BIT) in CMD_FAMILIES:
                self._async_show_commanded({"Cmd": str(cmd & ~CMD_ON_BIT)}, replace=True)
