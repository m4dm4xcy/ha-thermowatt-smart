"""Base entity shared by all Thermowatt Smart platforms."""
from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ThermowattCoordinator
from .const import CMD_FAMILIES, CMD_ON_BIT, DEFAULT_ELEMENT_KW, DOMAIN, MAX_ELEMENT_KW, MIN_ELEMENT_KW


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


def _heater_device(coordinator: ThermowattCoordinator, serial: str) -> DeviceInfo:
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
        self._attr_device_info = _heater_device(coordinator, serial)

    @property
    def status(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._serial, {})

    @property
    def offline(self) -> bool:
        """The cloud reports this heater as not connected (Wi-Fi down)."""
        return self._serial in self.coordinator.offline

    @property
    def available(self) -> bool:
        # An offline heater's last reading is stale; don't show it as current.
        return super().available and not self.offline
