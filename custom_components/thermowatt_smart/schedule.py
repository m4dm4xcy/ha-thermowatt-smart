"""The auto mode's weekly schedule: read sparingly, edited as the app does.

In the app the schedule is the hours each day when the heater heats to the
scheduled temperature (one value for all of them); every other hour it keeps
T comfort. The cloud stores it as 24 temperatures per day (Monday first), so
the scheduled temperature is the schedule's highest value and T comfort its
lowest. Writing it works from a shared account: the heater follows within
about two minutes, while the cloud's own copy shows the change only minutes
later (so a read right after a write would undo it here).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import logging
import re
from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator, retry_wait
from .api import ThermowattApiError, ThermowattAuthError, ThermowattDeviceOfflineError, ThermowattRateLimitError
from .const import (
    DOMAIN,
    SCHEDULE_FRESH,
    SCHEDULE_MAX_AGE,
    SCHEDULE_RECHECK,
    SCHEDULE_SETTLE,
    SCHEDULE_STORE_VERSION,
)

_LOGGER = logging.getLogger(__name__)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NO_HOURS = "off"
_RANGE = re.compile(r"^(\d{1,2})(?::00)?(?:\s*-\s*(\d{1,2})(?::00)?)?$")


def schedule_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Where this entry's copy of each heater's schedule is kept across restarts."""
    return Store(hass, SCHEDULE_STORE_VERSION, f"{DOMAIN}.schedule.{entry_id}")


def comfort_of(days: list[list[int]]) -> int:
    return min(min(day) for day in days)


def scheduled_of(days: list[list[int]]) -> int | None:
    """The temperature of the on hours; None if no hour is on."""
    high = max(max(day) for day in days)
    return high if high > comfort_of(days) else None


def on_hours(days: list[list[int]], day: int) -> list[int]:
    comfort = comfort_of(days)
    return [hour for hour, value in enumerate(days[day]) if value > comfort]


def format_hours(hours: list[int]) -> str:
    """[6, 12, 13, 14] -> "06-07, 12-15" (each range ends at the hour it stops)."""
    if not hours:
        return NO_HOURS
    ranges, start, prev = [], hours[0], hours[0]
    for hour in [*hours[1:], None]:
        if hour is not None and hour == prev + 1:
            prev = hour
            continue
        ranges.append(f"{start:02d}-{prev + 1:02d}")
        if hour is not None:
            start = prev = hour
    return ", ".join(ranges)


def parse_hours(text: str) -> list[int]:
    """"06-07, 12-15" (or "6, 12-15", "off") -> on hours; ValueError if unreadable.

    A single hour means that one hour; a range's end is when it stops
    (12-15 is 12:00 to 15:00). "00-24" is the whole day.
    """
    text = text.strip().lower()
    if text in ("", NO_HOURS, "none"):
        return []
    hours: set[int] = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        match = _RANGE.match(part)
        if not match:
            raise ValueError(f"{part!r} isn't an hour or a range like 12-15")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) is not None else start + 1
        if not 0 <= start < end <= 24:
            raise ValueError(f"{part!r} isn't a range of hours from 00 to 24")
        hours.update(range(start, end))
    return sorted(hours)


def with_hours(days: list[list[int]], day: int, hours: list[int], scheduled: int) -> list[list[int]]:
    comfort = comfort_of(days)
    new = [list(d) for d in days]
    new[day] = [scheduled if hour in hours else comfort for hour in range(24)]
    return new


def with_scheduled(days: list[list[int]], value: int) -> list[list[int]]:
    comfort = comfort_of(days)
    return [[value if v > comfort else v for v in day] for day in days]


def with_comfort(days: list[list[int]], value: int) -> list[list[int]]:
    comfort = comfort_of(days)
    return [[value if v == comfort else v for v in day] for day in days]


@dataclass
class HeaterSchedule:
    days: list[list[int]]
    read_at: float  # when it was read or written (epoch seconds)
    written_at: float = 0.0  # our last write: the cloud's copy lags it
    # A scheduled temperature set while no hour is on, used for the next on hour.
    scheduled: int | None = field(default=None)
    # When saving a change last failed. The heater may have taken (part of) it,
    # so for a while the same values are sent again instead of skipped.
    failed_at: float = 0.0
    # T comfort itself (kept apart from the hours) may differ from the lowest
    # hour: it was sent, but the change then failed. Until one succeeds.
    comfort_unsure: bool = False


def remembered(days: list[list[int]], known: HeaterSchedule | None) -> int | None:
    """The on hours' temperature, or the last one known if these days have none.

    One that isn't above T comfort (raised since) is no use and left out.
    """
    choices = [scheduled_of(days)]
    if known is not None:
        choices += [scheduled_of(known.days), known.scheduled]
    comfort = comfort_of(days)
    return next((value for value in choices if value is not None and value > comfort), None)


class ThermowattScheduleCoordinator(DataUpdateCoordinator[dict[str, HeaterSchedule]]):
    """Each heater's schedule, read only when it may have changed.

    No timer: after a status poll it reads a heater's schedule when it has
    none, when its copy is older than SCHEDULE_MAX_AGE, or (at most every
    SCHEDULE_RECHECK) when /status's Tmsch disagrees with it. Copies are
    kept across restarts, so a restart costs nothing.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, status: ThermowattCoordinator) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} schedule", update_interval=None)
        self.status = status
        self.store = schedule_store(hass, entry.entry_id)
        self.data = {}
        self._tried: dict[str, float] = {}
        self._reading = False
        self._seen_poll = status.polls
        # Reads that failed in a row, per heater: each waits longer.
        self._failures: dict[str, int] = {}
        self._flushed = False

    async def async_load(self) -> None:
        try:
            saved = await self.store.async_load()
        except Exception:  # noqa: BLE001 - a damaged copy only costs a read
            _LOGGER.warning("Couldn't read the saved Thermowatt schedules; reading them again")
            return
        if not isinstance(saved, dict):
            return
        from .api import parse_schedule  # noqa: PLC0415

        now = dt_util.utcnow().timestamp()
        for serial, item in saved.items():
            if serial not in self.status.devices or not isinstance(item, dict):
                continue
            days = item.get("days")
            fields = {f"DayPrg_{d}": "".join(f"{v:02d}" for v in hours) for d, hours in enumerate(days)} if (
                isinstance(days, list) and all(isinstance(h, list) and all(isinstance(v, int) for v in h) for h in days)
            ) else None
            read_at = item.get("read_at")
            if not fields or parse_schedule(fields) is None or not isinstance(read_at, (int, float)) or read_at > now:
                continue
            scheduled = item.get("scheduled")
            # Missing in files from before 0.13.4.
            written, failed = (
                float(at) if isinstance(at, (int, float)) and at <= now else 0.0
                for at in (item.get("written_at"), item.get("failed_at"))
            )
            self.data[serial] = HeaterSchedule(
                days=days, read_at=float(read_at),
                scheduled=scheduled if isinstance(scheduled, int) else None,
                written_at=written, failed_at=failed,
                comfort_unsure=item.get("comfort_unsure") is True,
            )

    def _export(self) -> dict:
        return {
            serial: {
                "days": s.days, "read_at": s.read_at, "scheduled": s.scheduled,
                "written_at": s.written_at, "failed_at": s.failed_at,
                "comfort_unsure": s.comfort_unsure,
            }
            for serial, s in self.data.items()
        }

    @callback
    def _async_save(self) -> None:
        if self._flushed:
            return  # unloaded: the next setup's file must not be overwritten
        self.store.async_delay_save(self._export, 5)

    async def async_flush(self) -> None:
        """Write the copies now (on unload: a reload reads them first). Errors are logged."""
        self._flushed = True
        try:
            await self.store.async_save(self._export())
        except Exception:  # noqa: BLE001 - only costs a read later
            _LOGGER.warning("Couldn't save the Thermowatt schedules", exc_info=True)

    def _due(self, serial: str, now: float) -> bool:
        wait = retry_wait(self._failures[serial]) if serial in self._failures else SCHEDULE_RECHECK
        if now - self._tried.get(serial, 0.0) < wait:
            return False  # tried (or read) recently
        known = self.data.get(serial)
        if known is None or now - known.read_at >= SCHEDULE_MAX_AGE:
            return True
        if now - known.written_at < SCHEDULE_SETTLE or now - known.failed_at < SCHEDULE_SETTLE:
            return False
        if known.failed_at:
            return True  # see what became of the failed change
        tmsch = (self.status.data or {}).get(serial, {}).get("Tmsch")
        try:
            tmsch = int(float(tmsch))
        except (TypeError, ValueError, OverflowError):
            return False
        # Tmsch is the schedule's highest value: changed in the app.
        return tmsch != max(max(day) for day in known.days)

    @callback
    def async_status_updated(self) -> None:
        """After a status poll: read the schedules that may have changed."""
        if not self.status.last_update_success or self.status.polls == self._seen_poll:
            return  # a failed poll, or a command shown without a poll
        self._seen_poll = self.status.polls
        if self._reading or self.status.rate_limited:
            return
        now = dt_util.utcnow().timestamp()
        due = [s for s in self.status.devices if self.status.has_reading(s) and self._due(s, now)]
        if due:
            self._reading = True
            self.config_entry.async_create_background_task(
                self.hass, self._async_read(due), f"{DOMAIN} schedule"
            )

    async def _async_read(self, serials: list[str]) -> None:
        try:
            now = dt_util.utcnow().timestamp()
            for serial in serials:
                self._tried[serial] = now
            try:
                days, refused, limited = await self.hass.async_add_executor_job(self._read, serials)
            finally:
                self.status.async_after_requests()
            if limited is not None:
                self.status.async_note_rate_limit(limited)
            for serial in refused:
                self._failures[serial] = self._failures.get(serial, 0) + 1
            for serial, value in days.items():
                self._failures.pop(serial, None)
                known = self.data.get(serial)
                if known is not None and (
                    now - known.written_at < SCHEDULE_SETTLE or now - known.failed_at < SCHEDULE_SETTLE
                ):
                    continue  # written meanwhile: our copy is newer
                self.data[serial] = HeaterSchedule(
                    days=value, read_at=now, scheduled=remembered(value, known),
                    comfort_unsure=known is not None and known.comfort_unsure,
                )
            if days:
                self._async_save()
                self.async_set_updated_data(self.data)
        finally:
            self._reading = False

    def _read(
        self, serials: list[str]
    ) -> tuple[dict[str, list[list[int]]], list[str], ThermowattRateLimitError | None]:
        """The schedules that could be read, the heaters that failed, and a rate limit that stopped it.

        One heater without a readable schedule doesn't keep the others from
        theirs. An expired session stops it too; the status poll handles that.
        """
        out: dict[str, list[list[int]]] = {}
        refused: list[str] = []
        for serial in serials:
            try:
                out[serial] = self.status.client.get_schedule(serial)
            except ThermowattRateLimitError as err:
                return out, refused, err
            except ThermowattAuthError as err:
                _LOGGER.debug("Couldn't read the Thermowatt schedule: %s", err)
                break
            except ThermowattDeviceOfflineError:
                continue  # the status poll shows it; read it when it's back
            except ThermowattApiError as err:
                _LOGGER.debug("Couldn't read the Thermowatt schedule: %s", err)
                refused.append(serial)
        return out, refused, None

    @staticmethod
    def minute_of_week(zone_name: object) -> int:
        """The heater's local time as minutes since Monday 00:00 (the app sends it with a save).

        The heater's time zone is /status's Country; Home Assistant's if
        that's missing or unknown. Blocking (may load time zone data).
        """
        zone = None
        if isinstance(zone_name, str) and zone_name:
            try:
                zone = dt_util.get_time_zone(zone_name)
            except (ValueError, OSError):  # not a time zone name
                zone = None
        now = dt_util.now(zone)
        return now.weekday() * 1440 + now.hour * 60 + now.minute

    def write_job(
        self, serial: str, change: Callable[[HeaterSchedule], list[list[int]]], comfort: int | None = None
    ) -> Callable[[], None]:
        """A blocking job for the entity's command path: read if stale, change, save.

        Reads the cloud's copy first unless ours is fresh or is our own
        recent write (which the cloud doesn't show yet). Only one may run
        at a time per heater (_async_command).
        """
        zone_name = (self.status.data or {}).get(serial, {}).get("Country")
        client = self.status.client

        def job() -> None:
            now = dt_util.utcnow().timestamp()
            known = self.data.get(serial)
            if known is None or (
                now - known.read_at >= SCHEDULE_FRESH and now - known.written_at >= SCHEDULE_SETTLE
            ):
                days = client.get_schedule(serial)
                self._failures.pop(serial, None)
                known = HeaterSchedule(
                    days=days, read_at=now, scheduled=remembered(days, known),
                    failed_at=known.failed_at if known else 0.0,
                    comfort_unsure=known is not None and known.comfort_unsure,
                )
                # Kept even if the change is refused: the read isn't wasted.
                self.data[serial] = known
            new_days = change(known)
            settled = now - known.failed_at >= SCHEDULE_SETTLE
            if settled and new_days == known.days and (
                comfort is None or (comfort == comfort_of(known.days) and not known.comfort_unsure)
            ):
                return  # the schedule already says this: nothing to send
            try:
                if comfort is not None:
                    client.set_comfort(serial, comfort)
                client.set_schedule(serial, new_days, self.minute_of_week(zone_name))
            except ThermowattApiError:
                self.data[serial] = replace(
                    known, failed_at=now, comfort_unsure=known.comfort_unsure or comfort is not None
                )
                raise
            self.data[serial] = HeaterSchedule(
                days=new_days, read_at=now, written_at=now,
                scheduled=remembered(new_days, known),
                comfort_unsure=known.comfort_unsure and comfort is None,
            )

        return job

    @callback
    def async_written(self) -> None:
        self._async_save()
        self.async_set_updated_data(self.data)

