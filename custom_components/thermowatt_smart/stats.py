"""The heater's own heating records (/stats), read sparingly for the cloud energy sensor.

The cloud keeps minutes of heating per hour, day and month for each heater
(what the app's consumption page shows). This reads the current month's
per-day figures, whose sum only grows during the month, so a read that comes
late still counts everything: reads only happen when there can be something
new, to spare the daily request quota.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator, retry_wait
from .api import ThermowattApiError, ThermowattAuthError, ThermowattDeviceOfflineError, ThermowattRateLimitError
from .const import DOMAIN, HEATING_BIT, STATS_FALLBACK_INTERVAL, STATS_MIN_INTERVAL

_LOGGER = logging.getLogger(__name__)


# Failed reads in a row after which a new month is counted without the
# previous one's last minutes.
PREV_MONTH_TRIES = 3


def month_is_older(month: str, than: str) -> bool:
    """Whether a records month ("2026-12") comes before another; False if unreadable."""
    try:
        year, number = map(int, month.split("-")[:2])
        other_year, other_number = map(int, than.split("-")[:2])
    except ValueError:
        return False
    return (year, number) < (other_year, other_number)


def heating_minutes(result: dict[str, Any]) -> int | None:
    """Total minutes of heating in a /stats answer (all slots, all tariff bands).

    Each slot is like {"f1": 0, "f23": "4"}; values may be numbers or
    numeric strings. 0 if it has no slots (a month that has just begun);
    None if nothing in it is readable.
    """
    data = result.get("data")
    if not isinstance(data, dict):
        return None
    if not data:
        return 0
    total, readable = 0, False
    for slot in data.values():
        if not isinstance(slot, dict):
            continue
        for value in slot.values():
            try:
                minutes = float(value)
            except (TypeError, ValueError):
                continue
            if minutes == minutes and 0 <= minutes < 1e6:  # not NaN, not absurd
                total += minutes
                readable = True
    return round(total) if readable else None


class ThermowattStatsCoordinator(DataUpdateCoordinator[dict[str, dict]]):
    """Reads each heater's month of heating records, only when worth a request.

    No timer of its own: after each status poll it reads if at least
    STATS_MIN_INTERVAL has passed and a poll has seen the element heating
    since the last read, or if STATS_FALLBACK_INTERVAL has passed anyway
    (short heats can fall between polls). Data per heater:
    {"month": <lastmonth answer>, "prev": <prevmonth answer or None>}; the
    previous month is read only once, when the month changes, so its last
    minutes aren't lost.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, status: ThermowattCoordinator) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} stats", update_interval=None)
        self.status = status
        # Not right after a restart: the sensors restore their totals, and the
        # first read waits as if one had just happened.
        self._last_read: datetime = dt_util.utcnow()
        self._heating_seen = False
        self._reading = False
        self._seen_poll = status.polls
        # Month ("2026-12") each heater's sensor last counted, so a new month
        # triggers one read of the previous one. Kept by the sensors, once
        # they have counted it.
        self.known_month: dict[str, str] = {}
        # Reads that failed in a row, per heater, and when it's asked again.
        self._failures: dict[str, int] = {}
        self._retry_at: dict[str, datetime] = {}

    @callback
    def async_status_updated(self) -> None:
        """After a status poll: note heating, and read the records if due."""
        if not self.status.last_update_success or self.status.polls == self._seen_poll:
            return  # a failed poll, or a command shown without a poll
        self._seen_poll = self.status.polls
        for serial, reading in (self.status.data or {}).items():
            if not self.status.has_reading(serial):
                continue
            try:
                flags = int(float(reading.get("WaterHeaterSts")))
            except (TypeError, ValueError, OverflowError):
                continue
            if flags & HEATING_BIT:
                self._heating_seen = True
        if self._reading or self.status.rate_limited or not any(map(self._ready, self.status.devices)):
            return
        since = dt_util.utcnow() - self._last_read
        due = since >= timedelta(seconds=STATS_FALLBACK_INTERVAL) or (
            self._heating_seen and since >= timedelta(seconds=STATS_MIN_INTERVAL)
        )
        if due:
            self._reading = True
            self.config_entry.async_create_background_task(
                self.hass, self._async_read(), f"{DOMAIN} heating records"
            )

    def _ready(self, serial: str) -> bool:
        """Whether to read this heater: it answers, and isn't waiting after failed reads."""
        now = dt_util.utcnow()
        return self.status.has_reading(serial) and now >= self._retry_at.get(serial, now)

    async def async_request_refresh(self) -> None:
        """Do nothing for homeassistant.update_entity: reads follow the status polls, when due."""

    async def _async_read(self) -> None:
        try:
            await self.async_refresh()
        finally:
            self._reading = False

    def _read_every_heater(self) -> tuple[dict[str, dict], ThermowattApiError | None]:
        """The records that could be read, and the last error, if any.

        One heater without records doesn't keep the others from theirs; a
        rate limit or an expired session stops the round.
        """
        client = self.status.client
        data: dict[str, dict] = {}
        error: ThermowattApiError | None = None
        now = dt_util.utcnow()
        for serial in self.status.devices:
            if not self._ready(serial):
                continue
            try:
                month = client.get_stats(serial, "lastmonth")
                prev = None
                known = self.known_month.get(serial)
                reference = month.get("reference")
                if known is not None and isinstance(reference, str) and reference != known and (
                    not month_is_older(reference, known)
                ):
                    # If this fails, neither is counted: the next read tries
                    # both again, so the old month's last minutes aren't lost.
                    # Not forever: without them the new month still counts.
                    if self._failures.get(serial, 0) < PREV_MONTH_TRIES:
                        prev = client.get_stats(serial, "prevmonth")
            except (ThermowattRateLimitError, ThermowattAuthError) as err:
                return data, err
            except ThermowattDeviceOfflineError as err:
                error = err
                continue
            except ThermowattApiError as err:
                _LOGGER.debug("Couldn't read the heating records of %s: %s", serial, err)
                self._failures[serial] = self._failures.get(serial, 0) + 1
                self._retry_at[serial] = now + timedelta(seconds=retry_wait(self._failures[serial]))
                error = err
                continue
            self._failures.pop(serial, None)
            self._retry_at.pop(serial, None)
            data[serial] = {"month": month, "prev": prev}
        return data, error

    async def _async_update_data(self) -> dict[str, dict]:
        # Whatever happens, wait a full interval before the next try: a
        # failing read must not repeat at every poll.
        self._last_read = dt_util.utcnow()
        self._heating_seen = False
        try:
            data, error = await self.hass.async_add_executor_job(self._read_every_heater)
        finally:
            self.status.async_after_requests()
        if isinstance(error, ThermowattRateLimitError):
            self.status.async_note_rate_limit(error)
        if error is not None and not data:
            # The status poll handles an expired session.
            raise UpdateFailed(f"Couldn't read the heating records: {error}") from error
        return data
