"""Shared base for the entities that show and edit the auto schedule."""
from __future__ import annotations

from collections.abc import Callable

from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError

from .entity import ThermowattEntity, as_int
from .schedule import HeaterSchedule, scheduled_of


class ThermowattScheduleEntity(ThermowattEntity):
    """Follows the heater's status (availability) and its schedule (values)."""

    _attr_entity_category = EntityCategory.CONFIG

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.schedule.async_add_listener(self.async_write_ha_state))

    @property
    def known(self) -> HeaterSchedule | None:
        return self.coordinator.schedule.data.get(self._serial)

    @property
    def available(self) -> bool:
        # Unknown until the schedule's first read (after the first poll).
        return super().available and self.known is not None

    def scheduled_temperature(self, schedule: HeaterSchedule) -> int | None:
        """The on hours' temperature: from the schedule, else remembered, else /status's Tmsch."""
        value = scheduled_of(schedule.days) or schedule.scheduled
        if value is None:
            tmsch = as_int(self.status.get("Tmsch"))
            comfort = min(min(day) for day in schedule.days)
            value = tmsch if tmsch is not None and tmsch > comfort else None
        return value

    async def _async_write(
        self, change: Callable[[HeaterSchedule], list[list[int]]], comfort: int | None = None
    ) -> None:
        """Save a changed schedule (and T comfort first, if given), then show it."""
        schedule = self.coordinator.schedule
        async with schedule.write_lock(self._serial):
            try:
                await self._async_send(schedule.write_job(self._serial, change, comfort))
            finally:
                # Also after a failure: the job may have read a newer copy.
                schedule.async_written()


def refuse(message: str) -> ServiceValidationError:
    return ServiceValidationError(message)
