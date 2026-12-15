"""Number platform for Thermowatt Smart: the auto schedule's temperatures."""
from __future__ import annotations

import math

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThermowattCoordinator
from .const import DOMAIN, MAX_TEMP, MIN_TEMP
from .entity import as_int
from .schedule import HeaterSchedule, comfort_of, scheduled_of, with_comfort, with_scheduled
from .schedule_entity import ThermowattScheduleEntity, refuse


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    new: list[NumberEntity] = []
    for serial in coordinator.devices:
        new.append(ThermowattScheduledTemperature(coordinator, serial))
        new.append(ThermowattComfortTemperature(coordinator, serial))
    async_add_entities(new)


def _whole(value: float) -> int:
    if not math.isfinite(value):
        raise refuse(f"{value} isn't a temperature")
    return math.floor(value + 0.5)


class _ScheduleTemperature(ThermowattScheduleEntity, NumberEntity):
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    @property
    def _lowest(self) -> int:
        low = as_int(self.status.get("T_set_min"))
        return MIN_TEMP if low is None else low

    @property
    def _highest(self) -> int:
        high = as_int(self.status.get("T_set_max"))
        return MAX_TEMP if high is None else high


class ThermowattScheduledTemperature(_ScheduleTemperature):
    """The temperature of the schedule's on hours (the app's auto temperature)."""

    _attr_translation_key = "scheduled_temperature"
    _attr_icon = "mdi:thermometer-auto"

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "scheduled_temperature")

    @property
    def native_value(self) -> int | None:
        known = self.known
        return None if known is None else self.scheduled_temperature(known)

    @property
    def native_min_value(self) -> float:
        known = self.known
        return self._lowest if known is None else max(self._lowest, comfort_of(known.days) + 1)

    @property
    def native_max_value(self) -> float:
        return self._highest

    async def async_set_native_value(self, value: float) -> None:
        temp = _whole(value)
        if not self.native_min_value <= temp <= self._highest:
            raise refuse(f"{temp} °C is outside {self.native_min_value:g}-{self._highest} °C (above T comfort)")
        known = self.known
        if known is not None and scheduled_of(known.days) is None:
            # No hour is on: nothing to send. Kept for the first on hour.
            known.scheduled = temp
            self.coordinator.schedule.async_written()
            return

        def change(schedule: HeaterSchedule) -> list[list[int]]:
            if temp <= comfort_of(schedule.days):
                raise refuse(f"{temp} °C isn't above T comfort ({comfort_of(schedule.days)} °C)")
            schedule.scheduled = temp
            return with_scheduled(schedule.days, temp)

        await self._async_write(change)


class ThermowattComfortTemperature(_ScheduleTemperature):
    """T comfort: kept outside the schedule's on hours."""

    _attr_translation_key = "comfort_temperature"
    _attr_icon = "mdi:thermometer-low"

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "comfort_temperature")

    @property
    def native_value(self) -> int | None:
        known = self.known
        return None if known is None else comfort_of(known.days)

    @property
    def native_min_value(self) -> float:
        known = self.known
        return self._lowest if known is None else min(self._lowest, comfort_of(known.days))

    @property
    def native_max_value(self) -> float:
        known = self.known
        scheduled = None if known is None else self.scheduled_temperature(known)
        return self._highest if scheduled is None else min(self._highest, scheduled - 1)

    async def async_set_native_value(self, value: float) -> None:
        temp = _whole(value)
        if not self.native_min_value <= temp <= self.native_max_value:
            raise refuse(
                f"{temp} °C is outside {self.native_min_value:g}-{self.native_max_value:g} °C "
                "(below the scheduled temperature)"
            )

        def change(schedule: HeaterSchedule) -> list[list[int]]:
            scheduled = scheduled_of(schedule.days)
            if scheduled is not None and temp >= scheduled:
                raise refuse(f"{temp} °C isn't below the scheduled temperature ({scheduled} °C)")
            return with_comfort(schedule.days, temp)

        # The app sends T comfort itself first, then the schedule with it.
        await self._async_write(change, comfort=temp)
