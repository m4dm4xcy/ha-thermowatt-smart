"""Binary sensors for Thermowatt Smart: heating, fault, high ambient pause, anti-legionella, boost, remote control, online."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThermowattCoordinator
from .const import DOMAIN, REMOTE_CONTROL_BIT
from .entity import ThermowattEntity, as_int
from .errors import HIGH_AMBIENT_PAUSE_BIT

# WaterHeaterSts bit 0x08: an antibacterial (anti-legionella) cycle is
# running, the bit the app checks for its antibacterial notice.
ANTI_LEGIONELLA_BIT = 0x08
# WaterHeaterSts bit 0x10: boost is running (what the app checks).
BOOST_BIT = 0x10


@dataclass(frozen=True, kw_only=True)
class FlagDescription(BinarySensorEntityDescription):
    """On when `bit` is set in the /status bit field `field`."""

    field: str
    bit: int
    # Also show the whole field as this attribute (for unexplained bits).
    raw_attribute: str | None = None


FLAG_SENSORS: tuple[FlagDescription, ...] = (
    # The element is on right now (bit 0; 32 -> 33 seen while heating). No
    # device class: "heat" would show Hot/Normal; the translation says
    # Heating/Idle (states stay on/off for automations).
    FlagDescription(
        key="heating", field="WaterHeaterSts", bit=0x01, raw_attribute="status_flags",
    ),
    # Paused because it's too hot around the heater; it resumes by itself as
    # it cools, so don't force heating.
    FlagDescription(
        key="high_ambient_pause", field="NonVolatileErrors", bit=HIGH_AMBIENT_PAUSE_BIT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # A sanitation cycle the heater runs on its own, heating high for a while;
    # independent of the mode and of the heating sensor.
    FlagDescription(
        key="anti_legionella", field="WaterHeaterSts", bit=ANTI_LEGIONELLA_BIT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Only some thermostat models have boost (the app offers it by heater
    # type; "TMEC" heaters don't get it), so disabled by default (0.12.1).
    FlagDescription(
        key="boost", field="WaterHeaterSts", bit=BOOST_BIT,
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_registry_enabled_default=False,
    ),
    # The thermostat's knob is in its Wi-Fi ("OPK") position. Off means the
    # heater only follows its knob: commands from here are refused.
    FlagDescription(
        key="remote_control", field="WaterHeaterSts", bit=REMOTE_CONTROL_BIT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    sensors: list[BinarySensorEntity] = []
    for serial in coordinator.devices:
        sensors.extend(ThermowattFlagSensor(coordinator, serial, desc) for desc in FLAG_SENSORS)
        sensors.append(ThermowattFaultBinarySensor(coordinator, serial))
        sensors.append(ThermowattOnlineBinarySensor(coordinator, serial))
    async_add_entities(sensors)


class ThermowattOnlineBinarySensor(ThermowattEntity, BinarySensorEntity):
    """Off while the cloud reports the heater as not connected (Wi-Fi down).

    Available whenever polling works, offline or not; unavailable while the
    cloud itself can't be read (then the heater's state is unknown).
    """

    _attr_translation_key = "online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "online")

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self._serial not in self.coordinator.failed

    @property
    def is_on(self) -> bool:
        return not self.offline


class ThermowattFlagSensor(ThermowattEntity, BinarySensorEntity):
    """One bit of a /status bit field (see FLAG_SENSORS)."""

    entity_description: FlagDescription

    def __init__(self, coordinator: ThermowattCoordinator, serial: str, description: FlagDescription) -> None:
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description
        self._attr_translation_key = description.key

    def _field(self) -> int | None:
        return as_int(self.status.get(self.entity_description.field))

    @property
    def is_on(self) -> bool | None:
        flags = self._field()
        return None if flags is None else bool(flags & self.entity_description.bit)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        name = self.entity_description.raw_attribute
        return {name: self._field()} if name else None


class ThermowattFaultBinarySensor(ThermowattEntity, BinarySensorEntity):
    """On when the heater reports an error code (except the high-ambient pause)."""

    _attr_translation_key = "fault"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "fault")

    def _error_codes(self) -> dict[str, int | None]:
        return {
            "volatile_errors": as_int(self.status.get("VolatileErrors")),
            "non_volatile_errors": as_int(self.status.get("NonVolatileErrors")),
        }

    @property
    def is_on(self) -> bool | None:
        codes = self._error_codes()
        if all(code is None for code in codes.values()):
            return None
        lasting = (codes["non_volatile_errors"] or 0) & ~HIGH_AMBIENT_PAUSE_BIT
        return bool(codes["volatile_errors"] or lasting)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._error_codes()
