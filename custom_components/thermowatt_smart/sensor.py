"""Sensor platform for Thermowatt Smart: temperatures, error codes, estimated power and energy, Wi-Fi signal."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator
from .api import REQUEST_KINDS
from .const import CONF_ELEMENT_KW, DOMAIN
from .entity import ThermowattEntity, as_float, as_int, valid_element_kw
from .errors import active_errors

# WaterHeaterSts bit 0: the element is heating.
HEATING_BIT = 0x01


@dataclass(frozen=True, kw_only=True)
class StatusSensorDescription(SensorEntityDescription):
    """A sensor that shows one /status field, converted from its string."""

    field: str
    convert: Callable[[Any], float | int | None] = as_float


_CELSIUS = {
    "device_class": SensorDeviceClass.TEMPERATURE,
    "state_class": SensorStateClass.MEASUREMENT,
    "native_unit_of_measurement": UnitOfTemperature.CELSIUS,
}

STATUS_SENSORS: tuple[StatusSensorDescription, ...] = (
    # Water temperature in the tank.
    StatusSensorDescription(key="current_temperature", field="T_Avg", **_CELSIUS),
    # Around the heater and its electronics.
    StatusSensorDescription(
        key="ambient_temperature", field="TAmb", entity_category=EntityCategory.DIAGNOSTIC, **_CELSIUS
    ),
    # Disabled by default, as signal strength usually is.
    StatusSensorDescription(
        key="wifi_signal",
        field="Rssi",
        convert=as_int,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # Minutes. Read 20 while heating 40 -> 46 C in manual and 0 when idle,
    # so probably the time left to reach the target; not yet confirmed to
    # count down, so the name stays neutral. The app doesn't use the field,
    # so it is disabled by default (since 0.12.1; existing entities keep
    # their setting).
    StatusSensorDescription(
        key="time_remaining",
        field="TimeRemaining",
        convert=as_int,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    kw = valid_element_kw(entry.options.get(CONF_ELEMENT_KW))
    new: list[SensorEntity] = []
    for serial in coordinator.devices:
        new.extend(ThermowattStatusSensor(coordinator, serial, desc) for desc in STATUS_SENSORS)
        new.append(ThermowattEnergySensor(coordinator, serial, kw))
        new.append(ThermowattPowerSensor(coordinator, serial, kw))
        new.append(ThermowattErrorSensor(coordinator, serial))
    if coordinator.devices:
        # The request count belongs to the account, not a heater; it goes
        # on the first heater's device.
        first = next(iter(coordinator.devices))
        new.append(ThermowattApiRequestsSensor(coordinator, first))
    async_add_entities(new)


class ThermowattStatusSensor(ThermowattEntity, SensorEntity):
    """One /status field (see STATUS_SENSORS)."""

    entity_description: StatusSensorDescription

    def __init__(
        self, coordinator: ThermowattCoordinator, serial: str, description: StatusSensorDescription
    ) -> None:
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description
        self._attr_translation_key = description.key

    @property
    def native_value(self) -> float | int | None:
        desc = self.entity_description
        return desc.convert(self.status.get(desc.field))


class ThermowattErrorSensor(ThermowattEntity, SensorEntity):
    """The heater's active error codes ("E2, E4"), or "OK" when there are none.

    The `errors` attribute describes each one; `needs_reset` is true when one
    of them only clears after a technician resets the thermostat. The
    high-ambient pause isn't an error (it has its own sensor). Unknown when
    the reading has no error fields.
    """

    _attr_translation_key = "errors"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "errors")

    @property
    def native_value(self) -> str | None:
        found = active_errors(self.status)
        if found is None:
            return None
        # One code per kind ("E2" twice for two probes reads oddly).
        return ", ".join(dict.fromkeys(error.code for error in found)) or "OK"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        found = active_errors(self.status) or []
        return {
            "errors": [f"{error.code}: {error.description}" for error in found],
            "needs_reset": any(error.needs_reset for error in found),
        }


class ThermowattPowerSensor(ThermowattEntity, SensorEntity):
    """Estimated power: the element's rated power while it heats, else 0 W.

    No meter is involved: it follows the heating bit of the last reading
    (Configure sets the element power), for the energy dashboard's power
    graphs. Unknown when the reading has no heating flag.
    """

    _attr_translation_key = "power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: ThermowattCoordinator, serial: str, element_kw: float) -> None:
        super().__init__(coordinator, serial, "power")
        self._watts = round(element_kw * 1000)

    @property
    def native_value(self) -> int | None:
        flags = as_int(self.status.get("WaterHeaterSts"))
        if flags is None:
            return None
        return self._watts if flags & HEATING_BIT else 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"element_kw": self._watts / 1000}


class ThermowattApiRequestsSensor(ThermowattEntity, SensorEntity):
    """Requests this integration sent to the Thermowatt cloud in the last 24 h.

    The account's daily quota (about 500, shared with the app) is the reason
    this exists: compare it with the app's daily-limit warnings. Counted
    locally, so it costs no requests; the log is kept across restarts.
    """

    _attr_translation_key = "api_requests"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "requests"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cloud-upload-outline"

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "api_requests")

    @property
    def available(self) -> bool:
        # A local count: still meaningful (most of all) while polls fail.
        return True

    @property
    def native_value(self) -> int:
        return self.coordinator.client.request_counts()["total"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        client = self.coordinator.client
        counts = client.request_counts()
        since = dt_util.utc_from_timestamp(client.counting_since)
        attrs: dict[str, Any] = {kind: counts[kind] for kind in REQUEST_KINDS}
        attrs["counting_since"] = since.isoformat()
        # False until requests have been counted for a whole day (the log
        # is kept across restarts, so a restart doesn't reset it).
        attrs["full_day"] = dt_util.utcnow() - since >= timedelta(days=1)
        return attrs


class ThermowattEnergySensor(ThermowattEntity, RestoreSensor):
    """An energy estimate: element power x time the heater reports heating.

    No meter is involved. Between two successful polls, if the second one
    says the element is on, the element's rated power (Configure, default
    3 kW) counts for the time in between. Rough tracking only; it can
    under-count after outages and never counts time it has no reading for.
    """

    _attr_translation_key = "energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator: ThermowattCoordinator, serial: str, element_kw: float) -> None:
        super().__init__(coordinator, serial, "energy")
        self._kw = element_kw
        self._kwh = 0.0
        # When the last successful poll was counted; None until added.
        self._counted_until: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Carry the total across restarts; the restart gap itself isn't counted.
        if (saved := await self.async_get_last_sensor_data()) is not None:
            self._kwh = as_float(saved.native_value) or 0.0
        self._counted_until = dt_util.utcnow()

    @property
    def native_value(self) -> float:
        return round(self._kwh, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"element_kw": self._kw}

    @callback
    def _handle_coordinator_update(self) -> None:
        # A failed poll keeps the previous data, which says nothing about the
        # time since, so only successful polls count. The gap is capped at two
        # poll intervals: after an hour-long quota backoff, one "heating"
        # reading must not become an hour of heating.
        if self.coordinator.last_update_success:
            if self.offline:
                # The reading is the stale one from before it went offline:
                # count nothing, and don't let the gap count later either.
                self._counted_until = dt_util.utcnow()
            else:
                self._count_since_last_poll(dt_util.utcnow())
        super()._handle_coordinator_update()

    def _count_since_last_poll(self, now: datetime) -> None:
        if self._counted_until is not None:
            seconds = (now - self._counted_until).total_seconds()
            seconds = min(seconds, 2 * self.coordinator.base_interval.total_seconds())
            heating = (as_int(self.status.get("WaterHeaterSts")) or 0) & HEATING_BIT
            if heating and seconds > 0:
                self._kwh += self._kw * seconds / 3600
        self._counted_until = now
