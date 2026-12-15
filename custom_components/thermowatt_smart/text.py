"""Text platform for Thermowatt Smart: the auto schedule's on hours, one entity per weekday."""
from __future__ import annotations

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThermowattCoordinator
from .const import DOMAIN
from .schedule import DAYS, HeaterSchedule, format_hours, on_hours, parse_hours, with_hours
from .schedule_entity import ThermowattScheduleEntity, refuse


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        ThermowattScheduleHours(coordinator, serial, day) for serial in coordinator.devices for day in range(7)
    )


class ThermowattScheduleHours(ThermowattScheduleEntity, TextEntity):
    """The hours one weekday heats to the scheduled temperature, like "06-07, 12-18".

    Each range ends when heating stops (12-18 is 12:00 to 18:00); "off" is
    no hours. Other hours keep T comfort. Used in auto mode.
    """

    _attr_icon = "mdi:calendar-clock"
    _attr_mode = TextMode.TEXT
    _attr_native_max = 120

    def __init__(self, coordinator: ThermowattCoordinator, serial: str, day: int) -> None:
        super().__init__(coordinator, serial, f"schedule_{DAYS[day]}")
        self._day = day
        self._attr_translation_key = f"schedule_{DAYS[day]}"

    @property
    def native_value(self) -> str | None:
        known = self.known
        return None if known is None else format_hours(on_hours(known.days, self._day))

    async def async_set_value(self, value: str) -> None:
        try:
            hours = parse_hours(value)
        except ValueError as err:
            raise refuse(f"Hours like 06-07, 12-18 (or off): {err}") from err

        def change(schedule: HeaterSchedule) -> list[list[int]]:
            scheduled = self.scheduled_temperature(schedule)
            if hours and scheduled is None:
                raise refuse("Set the Scheduled temperature first: no hour is on yet, so it isn't known.")
            new = with_hours(schedule.days, self._day, hours, scheduled or 0)
            if scheduled is not None and min(min(day) for day in new) == scheduled:
                raise refuse("Leave at least one hour of the week off: the heater keeps T comfort then.")
            return new

        await self._async_write(change)
