"""Date platform for Thermowatt Smart: the holiday mode's return date."""
from __future__ import annotations

from datetime import date, timedelta

from homeassistant.components.date import DateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator
from .const import CMD_ON_BIT, DOMAIN, HOLIDAY_CMD, MAX_HOLIDAY_DAYS
from .entity import ThermowattEntity, as_int, decode_mode


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(ThermowattHolidayDate(coordinator, serial) for serial in coordinator.devices)


def minutes_until(day: date) -> int:
    """Whole minutes from now until the start of `day` in Home Assistant's time zone."""
    start = dt_util.start_of_local_day(day)
    return max(0, int((start - dt_util.now()).total_seconds() // 60))


class ThermowattHolidayDate(ThermowattEntity, DateEntity):
    """When holiday mode ends; setting a date starts holiday mode until then.

    Shown only while the heater is in holiday mode: the heater reports the
    minutes left (Time_Back_Cmd) and, like the app, the date is now plus
    those minutes. On that date the heater goes back to its previous mode.
    """

    _attr_translation_key = "holiday_end"
    _attr_icon = "mdi:calendar-end"

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, "holiday_end")

    @property
    def native_value(self) -> date | None:
        if decode_mode(self.status.get("Cmd")) != "holiday":
            return None
        minutes = as_int(self.status.get("Time_Back_Cmd"))
        if minutes is None or minutes < 0:
            return None
        # As the app shows it: the end is a minute after the reported minutes.
        return (dt_util.now() + timedelta(minutes=minutes + 1)).date()

    async def async_set_value(self, value: date) -> None:
        today = dt_util.now().date()
        if not today < value <= today + timedelta(days=MAX_HOLIDAY_DAYS):
            raise ServiceValidationError(
                f"Choose a return date from tomorrow to {MAX_HOLIDAY_DAYS} days ahead "
                f"(asked for {value.isoformat()})."
            )
        if self._already(("Cmd", "Time_Back_Cmd"), self.native_value == value):
            return  # already on holiday until then
        await self._async_send(self.coordinator.client.set_holiday, self._serial, value)
        self._async_show_commanded(
            {"Cmd": str(HOLIDAY_CMD | CMD_ON_BIT), "Time_Back_Cmd": str(minutes_until(value))},
            replace=True,
        )
