"""The Thermowatt Smart integration (Thermowatt-based smart electric water heaters)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ThermowattApiError,
    ThermowattAuthError,
    ThermowattClient,
    ThermowattDeviceOfflineError,
    ThermowattRateLimitError,
)
from .const import (
    COMMAND_HOLD_SECONDS,
    CONF_ACCESS_TOKEN,
    CONF_APP_VERSION,
    CONF_DEVICE_UUID,
    CONF_DEVICES,
    CONF_DEVICES_READ,
    DEVICES_MAX_AGE,
    FRESH_READING_SECONDS,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_BACKOFF_INTERVAL,
    MAX_RETRY_AFTER,
    MIN_POLL_INTERVAL,
    QUOTA_BACKOFF_INTERVAL,
    REQUEST_LOG_SAVE_DELAY,
    REQUEST_LOG_VERSION,
)

_LOGGER = logging.getLogger(__name__)
RATE_LIMIT_ISSUE = "rate_limited"
PLATFORMS = [
    Platform.WATER_HEATER, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.DATE, Platform.NUMBER, Platform.TEXT,
]


@callback
def async_save_tokens(hass: HomeAssistant, entry: ConfigEntry, client: ThermowattClient) -> None:
    """Persist the client's current tokens in the entry if they changed."""
    access, refresh = client.tokens
    if not access or not refresh:
        return
    if (entry.data.get(CONF_ACCESS_TOKEN), entry.data.get(CONF_REFRESH_TOKEN)) == (access, refresh):
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_TOKEN: access, CONF_REFRESH_TOKEN: refresh}
    )


# Entry data that changes without needing a reload: the session tokens
# (compared separately), the saved heater list (and when it was read) and
# the legacy password.
_NO_RELOAD_KEYS = {CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_DEVICES, CONF_DEVICES_READ, CONF_PASSWORD}


def entry_snapshot(entry: ConfigEntry) -> tuple[dict, dict]:
    return dict(entry.options), {k: v for k, v in entry.data.items() if k not in _NO_RELOAD_KEYS}


def stored_tokens(entry: ConfigEntry) -> tuple[str | None, str | None]:
    return entry.data.get(CONF_ACCESS_TOKEN), entry.data.get(CONF_REFRESH_TOKEN)


def device_flag(value: Any) -> bool | None:
    """A /user-info flag (0/1, "0"/"1" or a bool) -> True/False; None if absent or unreadable."""
    if value is None or isinstance(value, bool):
        return value
    try:
        return bool(int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def retry_wait(failures: int) -> float:
    """Seconds to leave a heater alone after its extra reads failed this often in a row.

    An hour, doubling up to a day: a heater type without a schedule or
    heating records must not cost a request every hour.
    """
    return min(3600 * 2 ** min(max(failures, 1) - 1, 10), 86400)


def request_log_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Where this entry's request log (API requests sensor) is kept across restarts."""
    return Store(hass, REQUEST_LOG_VERSION, f"{DOMAIN}.requests.{entry_id}")


@callback
def async_save_request_log(store: Store, client: ThermowattClient) -> None:
    """Write the request log a little later (also done at shutdown)."""
    store.async_delay_save(client.export_request_log, REQUEST_LOG_SAVE_DELAY)


async def async_flush_request_log(store: Store, client: ThermowattClient) -> None:
    """Write the request log now (replacing a pending delayed write).

    Used on unload and when setup fails: the next setup starts by reading
    the file, so a write still waiting for its delay would be missed (and
    would later overwrite the newer log). A write error is logged, not raised.
    """
    try:
        await store.async_save(client.export_request_log())
    except Exception:  # noqa: BLE001 - losing the count must not break unload or setup
        _LOGGER.warning("Couldn't save the Thermowatt request log", exc_info=True)


class ThermowattCoordinator(DataUpdateCoordinator[dict[str, dict]]):
    """Polls /status for every device on the account, with backoff on errors."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ThermowattClient,
        devices: list[dict],
        request_store: Store,
    ) -> None:
        configured = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        if configured < MIN_POLL_INTERVAL:
            _LOGGER.warning(
                "Poll interval %s s is below the %s s minimum (the account's daily "
                "request quota is about 500); using %s s",
                configured, MIN_POLL_INTERVAL, MIN_POLL_INTERVAL,
            )
        self._base_interval = timedelta(seconds=max(configured, MIN_POLL_INTERVAL))
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=self._base_interval
        )
        self.client: ThermowattClient = client
        # Dates sent to the cloud (holiday end) follow Home Assistant's time zone.
        client.local_date = lambda: dt_util.now().date()
        self.devices = {d["seriale"]: d.get("nome", "Boiler") for d in devices if d.get("seriale")}
        # /user-info "type", e.g. "TMEC"; shown as the model ID on the device page.
        self.device_types = {d["seriale"]: d.get("type") for d in devices if d.get("seriale")}
        # /user-info "drm_visible": whether the heater has demand response
        # (Australia); the app hides it otherwise. None when not reported.
        self.drm_visible = {
            d["seriale"]: device_flag(d.get("drm_visible")) for d in devices if d.get("seriale")
        }
        # What this setup was built from, so the update listener can tell a
        # real change (options, account, a new session from a flow: reload)
        # from this integration saving its own refreshed tokens (no reload).
        self.entry_snapshot = entry_snapshot(entry)
        self.persisted_tokens = stored_tokens(entry)
        # True from a rate-limit/quota rejection until the next good poll.
        # Commands are refused meanwhile, so they don't spend more quota.
        self.rate_limited = False
        # Per heater: the /status fields of accepted commands that the cloud
        # hasn't reported yet, and until when to keep showing them.
        self._commanded: dict[str, tuple[dict[str, str], datetime]] = {}
        # Heaters the cloud reports as not connected (Wi-Fi down). Their
        # entities are unavailable (except Online) until a reading arrives.
        self.offline: set[str] = set()
        # Heaters whose last read failed while others answered. Also
        # unavailable; the poll itself counts as a success.
        self.failed: set[str] = set()
        # One command at a time per heater, each run to its end.
        self._command_locks: dict[str, asyncio.Lock] = {}
        self.request_store = request_store
        # Successful polls so far. Listeners also run when a command is shown
        # before the next poll; this tells those apart from real readings.
        self.polls = 0
        # When the last successful poll finished, and per heater the fields
        # our own commands have set since (with the time) and when a command
        # last failed: see state_is_current.
        self.last_poll_at: datetime | None = None
        # When the last poll started, or a rate limit began a new wait.
        self._tried_at: datetime | None = None
        self.sent: dict[str, dict[str, tuple[str, datetime]]] = {}
        self._failed_at: dict[str, datetime] = {}
        # Set once unloading starts: nothing is saved or shown after that.
        self.unloading = False
        # Read the heating records and the auto schedule (set at setup).
        self.stats: Any = None
        self.schedule: Any = None

    @callback
    def async_save_request_log(self) -> None:
        async_save_request_log(self.request_store, self.client)

    @callback
    def async_after_requests(self) -> None:
        """After any requests (poll, command, records read): keep tokens and count.

        A renewal may have rotated the tokens even if the request failed;
        saving them now means a restart doesn't start from a used refresh
        token. They are recorded first: Home Assistant runs the update
        listener as soon as the entry is saved, and it must see this as our
        own save (no reload).
        """
        if self.unloading:
            return  # async_close saves the final tokens; unload writes the log
        self._async_save_tokens()
        self.async_save_request_log()

    @callback
    def _async_save_tokens(self) -> None:
        if stored_tokens(self.config_entry) != self.persisted_tokens:
            return  # a sign-in just saved a new session: don't undo it
        if all(self.client.tokens):
            self.persisted_tokens = tuple(self.client.tokens)
        async_save_tokens(self.hass, self.config_entry, self.client)

    def has_reading(self, serial: str) -> bool:
        """Whether the last poll read this heater (else its data is an older reading)."""
        return serial not in self.offline and serial not in self.failed

    def command_lock(self, serial: str) -> asyncio.Lock:
        return self._command_locks.setdefault(serial, asyncio.Lock())

    async def async_request_refresh(self) -> None:
        """A poll asked for by hand (homeassistant.update_entity).

        Ignored sooner after the last try than the minimum poll interval (or
        the current backoff, after an error) and while a sign-in is needed,
        so an automation can't use up the daily quota this way. It still
        works for an entry whose automatic polling is switched off.
        """
        wait = timedelta(seconds=MIN_POLL_INTERVAL)
        if self.rate_limited or not self.last_update_success:
            wait = max(wait, self.update_interval or self._base_interval)
        if isinstance(self.last_exception, ConfigEntryAuthFailed) and not self.last_update_success:
            return
        if self._tried_at is not None and dt_util.utcnow() - self._tried_at < wait:
            _LOGGER.debug("Ignoring a request to update now: too soon after the last poll")
            return
        await super().async_request_refresh()

    async def async_stop(self, _event: Event) -> None:
        """Home Assistant is stopping, which doesn't unload entries: keep the last tokens."""
        await self.async_close()
        self.async_save_request_log()  # written with the final writes

    async def async_close(self) -> None:
        """Stop sending (on unload) and keep the tokens of a renewal still running.

        Unloading cancels a running poll, but not the request in its worker
        thread: wait for that one, or the tokens it receives would be lost.
        """
        self.unloading = True
        await self.hass.async_add_executor_job(self.client.close)
        for lock in list(self._command_locks.values()):
            async with lock:  # let commands finish; none can send any more
                pass
        self._async_save_tokens()

    @callback
    def async_note_rate_limit(self, err: ThermowattRateLimitError) -> None:
        """A command or an extra read was rate limited: pause as a refused poll does.

        Commands are refused until a poll succeeds, and the next poll waits
        for the backoff. The last reading stays on screen; it is still recent.
        """
        if self.rate_limited or self.unloading:
            return
        _LOGGER.warning("Thermowatt is rate limiting this account (%s); pausing commands", err)
        self.rate_limited = True
        self._back_off(err.retry_after, quota=err.daily)
        self._tried_at = dt_util.utcnow()
        self._async_rate_limit_issue(err)
        if self.last_update_success:
            # Same data: this only restarts the timer with the new interval.
            self.async_set_updated_data(self.data)

    @callback
    def async_command_failed(self, serial: str) -> None:
        """The cloud may have applied a failed command (a lost reply): trust nothing shown before it."""
        self.sent.pop(serial, None)
        self._commanded.pop(serial, None)
        self._failed_at[serial] = dt_util.utcnow()

    @callback
    def async_hold_commanded(self, serial: str, changes: dict[str, str], replace: bool = False) -> None:
        """Keep showing an accepted command until the cloud reports it.

        Right after a command the cloud still answers /status with the old
        state, so a poll landing then would undo the command on screen (and
        mislead automations) until the poll after. Polls inside
        COMMAND_HOLD_SECONDS keep these values unless they already match.
        `replace` drops fields held from earlier commands (a mode change
        makes an earlier manual target meaningless).
        """
        held = {} if replace or serial not in self._commanded else dict(self._commanded[serial][0])
        held.update(changes)
        sent = {} if replace else self.sent.get(serial, {})
        now = dt_util.utcnow()
        self.sent[serial] = {**sent, **{field: (value, now) for field, value in changes.items()}}
        self._commanded[serial] = (held, now + timedelta(seconds=COMMAND_HOLD_SECONDS))

    def _apply_commanded(self, data: dict[str, dict]) -> dict[str, dict]:
        """Overlay held commands on a fresh reading; drop them once confirmed or expired."""
        now = dt_util.utcnow()
        for serial, (held, until) in list(self._commanded.items()):
            reading = data.get(serial)
            if reading is None:
                continue
            if all(reading.get(field) == value for field, value in held.items()):
                del self._commanded[serial]  # the cloud has caught up
            elif now >= until:
                # Not applied in time: show what the heater reports.
                _LOGGER.debug("Thermowatt %s didn't report the command %s; showing its state", serial, held)
                del self._commanded[serial]
            else:
                _LOGGER.debug("Thermowatt %s still reports the pre-command state; keeping %s", serial, held)
                reading.update(held)
        return data

    @property
    def base_interval(self) -> timedelta:
        """The configured poll interval, without any backoff."""
        return self._base_interval

    @property
    def _issue_id(self) -> str:
        return f"{RATE_LIMIT_ISSUE}_{self.config_entry.entry_id}"

    @callback
    def _async_rate_limit_issue(self, err: ThermowattRateLimitError | None) -> None:
        """Show a Repairs notice while rate limited; remove it when polling recovers."""
        if err is None:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
            return
        if self.unloading:
            return
        minutes = round((self.update_interval or self._base_interval).total_seconds() / 60)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=RATE_LIMIT_ISSUE,
            translation_placeholders={
                "retry": "hourly" if err.daily else f"in about {minutes} minutes",
                "interval": str(int(self._base_interval.total_seconds())),
            },
        )

    @callback
    def async_clear_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    @callback
    def async_start_rate_limited(self, err: ThermowattRateLimitError) -> None:
        """Start after a rate limit at setup: no data yet, first poll after the backoff."""
        self.rate_limited = True
        self._back_off(err.retry_after, quota=err.daily)
        self._tried_at = dt_util.utcnow()
        self._async_rate_limit_issue(err)
        self.async_set_update_error(UpdateFailed(f"{err}; first poll in {self.update_interval}"))

    def _read_every_heater(self) -> tuple[dict[str, dict], set[str], set[str]]:
        """One /status per heater: the only request a poll makes.

        The heater list itself (/user-info) is read once, at setup. A heater
        the cloud reports as offline keeps its last reading (its entities
        show unavailable) and doesn't fail the poll: the cloud answered, so
        there's nothing to back off from. The same goes for a heater whose
        read fails while another one answers; if none does, the poll fails.
        """
        readings: dict[str, dict] = {}
        offline: set[str] = set()
        failed: set[str] = set()
        error: ThermowattApiError | None = None
        for serial in self.devices:
            try:
                readings[serial] = self.client.get_status(serial)
            except ThermowattDeviceOfflineError:
                offline.add(serial)
                readings[serial] = dict((self.data or {}).get(serial, {}))
            except (ThermowattAuthError, ThermowattRateLimitError):
                raise  # about the account, not this heater
            except ThermowattApiError as err:
                failed.add(serial)
                readings[serial] = dict((self.data or {}).get(serial, {}))
                error = err
        if error is not None and len(failed) + len(offline) == len(self.devices):
            raise error
        if failed - self.failed:
            _LOGGER.warning("Couldn't read %s of %s Thermowatt heaters: %s", len(failed), len(self.devices), error)
        return readings, offline, failed

    @callback
    def _async_note_offline(self, offline: set[str]) -> None:
        for serial in offline - self.offline:
            _LOGGER.warning(
                "Thermowatt heater %s is offline (the cloud can't reach it; check its Wi-Fi)",
                self.devices.get(serial, serial),
            )
        for serial in self.offline - offline:
            _LOGGER.info("Thermowatt heater %s is back online", self.devices.get(serial, serial))
        self.offline = offline

    def _back_off(self, retry_after: float | None, quota: bool = False) -> None:
        asked = timedelta(seconds=min(retry_after or 0, MAX_RETRY_AFTER))
        if quota:
            # Daily quota exhausted: the reset time is unknown, so check hourly
            # rather than spending requests that will only be refused.
            self.update_interval = max(
                timedelta(seconds=QUOTA_BACKOFF_INTERVAL),
                asked,
                self._base_interval,
            )
            return
        current = self.update_interval or self._base_interval
        ceiling = max(timedelta(seconds=MAX_BACKOFF_INTERVAL), self._base_interval)
        # Never sooner than now (an error during the hourly quota wait must
        # not shorten it) or than the cloud asked for.
        self.update_interval = max(min(current * 2, ceiling), current, asked)

    async def _async_update_data(self) -> dict[str, dict]:
        self._tried_at = dt_util.utcnow()
        try:
            data, offline, failed = await self.hass.async_add_executor_job(self._read_every_heater)
        except ThermowattAuthError as err:
            # Stops polling and asks the user to re-authenticate. We never
            # retry a password login automatically.
            raise ConfigEntryAuthFailed(str(err)) from err
        except ThermowattRateLimitError as err:
            if err.daily and not self.rate_limited:
                _LOGGER.warning(
                    "Thermowatt daily request limit reached; checking hourly until it resets. "
                    "If this repeats, raise the poll interval under Configure."
                )
            self.rate_limited = True
            self._back_off(err.retry_after, quota=err.daily)
            self._async_rate_limit_issue(err)
            raise UpdateFailed(f"{err}; backing off to {self.update_interval}") from err
        except ThermowattApiError as err:
            self._back_off(None)
            raise UpdateFailed(f"{err}; backing off to {self.update_interval}") from err
        finally:
            self.async_after_requests()

        self._async_note_offline(offline)
        self.failed = failed
        if self.rate_limited:
            self._async_rate_limit_issue(None)
        self.rate_limited = False
        if self.update_interval != self._base_interval:
            _LOGGER.info("Thermowatt poll recovered; back to %s interval", self._base_interval)
            self.update_interval = self._base_interval
        self.polls += 1
        self.last_poll_at = dt_util.utcnow()
        self.sent = {}
        return self._apply_commanded(data)

    def state_is_current(self, serial: str, fields: tuple[str, ...]) -> bool:
        """Whether this heater's shown values for these fields are known to be current.

        True if a poll read them, or our own command set them all, within
        FRESH_READING_SECONDS. Used to skip commands that ask for what the
        heater already shows; anything older could miss a change made in the
        app. After a failed command (which may have been applied) a poll
        counts only once the cloud has had time to show it.
        """
        if not self.has_reading(serial) or not self.last_update_success:
            return False
        oldest = dt_util.utcnow() - timedelta(seconds=FRESH_READING_SECONDS)
        failed = self._failed_at.get(serial)
        if self.last_poll_at is not None and self.last_poll_at >= oldest and (
            failed is None or self.last_poll_at - failed >= timedelta(seconds=COMMAND_HOLD_SECONDS)
        ):
            return True
        sent = self.sent.get(serial, {})
        status = (self.data or {}).get(serial, {})
        return all(
            field in sent and status.get(field) == sent[field][0] and sent[field][1] >= oldest for field in fields
        )


@callback
def _trim_email(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove spaces that versions before 0.10.2 kept around the email.

    Runs before the update listener is added, so it doesn't reload. The
    unique ID follows unless another entry already has the trimmed one.
    """
    email = entry.data[CONF_EMAIL]
    trimmed = email.strip()
    if trimmed == email:
        return
    changes: dict = {"data": {**entry.data, CONF_EMAIL: trimmed}}
    if entry.title == email:
        changes["title"] = trimmed
    unique_id = trimmed.lower()
    if entry.unique_id != unique_id:
        if any(other.unique_id == unique_id for other in hass.config_entries.async_entries(DOMAIN)):
            _LOGGER.warning(
                "%s is set up twice in Thermowatt Smart; both entries poll the same "
                "account and share its daily quota. Delete one of them.",
                trimmed,
            )
        else:
            changes["unique_id"] = unique_id
    hass.config_entries.async_update_entry(entry, **changes)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Start one account: reuse its session, read its heaters, start polling."""
    _trim_email(hass, entry)
    data = entry.data
    # A password is only stored by versions before 0.3.0; it is deleted
    # below as soon as there is a working session.
    client = ThermowattClient(
        data[CONF_EMAIL], data.get(CONF_PASSWORD), data[CONF_DEVICE_UUID], data[CONF_APP_VERSION],
        access_token=data.get(CONF_ACCESS_TOKEN), refresh_token=data.get(CONF_REFRESH_TOKEN),
    )
    # Before any request, so a restart doesn't reset the 24 h count.
    store = request_log_store(hass, entry.entry_id)
    try:
        client.load_request_log(await store.async_load())
    except Exception:  # noqa: BLE001 - a damaged log must not stop setup
        _LOGGER.warning("Couldn't read the saved Thermowatt request log; counting from now")
    try:
        return await _async_start(hass, entry, client, store)
    except Exception:
        # A failed setup is retried (or reauthenticated) with a new client
        # that reads the log first: write this attempt's requests now.
        await hass.async_add_executor_job(client.close)
        await async_flush_request_log(store, client)
        raise


async def _async_start(
    hass: HomeAssistant, entry: ConfigEntry, client: ThermowattClient, store: Store
) -> bool:
    """async_setup_entry after the client and its request log are ready."""

    saved = entry.data.get(CONF_DEVICES)
    read_at = entry.data.get(CONF_DEVICES_READ)
    if (
        saved
        and client.has_tokens
        and CONF_PASSWORD not in entry.data
        and isinstance(read_at, (int, float))
        and 0 <= time.time() - read_at < DEVICES_MAX_AGE
    ):
        # A restart doesn't read the heater list again (it rarely changes):
        # the saved one is recent. The first status poll checks the session
        # (a dead one goes to re-authentication, as before). Reconfigure and
        # re-authentication clear the date, so the list is read after them.
        devices: list[dict] | None = saved
    else:
        devices = None

    def _connect() -> list[dict]:
        # Reuse the stored session when possible; a restart should not cost a
        # password login. Fall back to exactly one login if it is dead.
        if client.has_tokens:
            try:
                return client.list_devices()
            except ThermowattAuthError:
                _LOGGER.debug("Stored Thermowatt session is no longer valid")
        # Raises ThermowattAuthError (-> reauth) when no password is stored,
        # which is the normal case from v0.3.0 on.
        client.login()
        return client.list_devices()

    rate_limited: ThermowattRateLimitError | None = None
    read_devices = devices is None
    try:
        if devices is None:
            devices = await hass.async_add_executor_job(_connect)
    except ThermowattAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except ThermowattRateLimitError as err:
        stored = entry.data.get(CONF_DEVICES)
        if not (stored and client.has_tokens):
            # Nothing to start with. Don't let HA's setup retry keep hammering
            # a rate-limited account; reauth puts the next try in the user's hands.
            _LOGGER.warning(
                "Thermowatt is rate limiting this account (%s). Polling is paused; "
                "wait for the lockout to clear, then re-authenticate from Devices & Services.",
                err,
            )
            raise ConfigEntryAuthFailed(str(err)) from err
        # The session is fine, only the quota is spent: start with the heaters
        # from the last successful setup and let the coordinator's backoff wait.
        _LOGGER.warning(
            "Thermowatt is rate limiting this account (%s); starting with the saved "
            "heater list and waiting before the first poll", err,
        )
        devices = stored
        rate_limited = err
    except ThermowattApiError as err:
        raise ConfigEntryNotReady(str(err)) from err
    finally:
        async_save_tokens(hass, entry, client)
        async_save_request_log(store, client)

    if CONF_PASSWORD in entry.data and client.has_tokens:
        # Older versions stored the password in plain text in
        # .storage/core.config_entries. Tokens are enough from here on; if the
        # session ever dies, the reauth flow asks for the password again.
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k != CONF_PASSWORD}
        )

    if len(devices) == 0:
        raise ConfigEntryNotReady("No heaters on this Thermowatt account (yet)")

    if rate_limited is None and read_devices:
        heaters = [
            {
                "seriale": d["seriale"],
                "nome": d.get("nome", "Boiler"),
                "type": d.get("type"),
                "drm_visible": device_flag(d.get("drm_visible")),
            }
            for d in devices
            if d.get("seriale")
        ]
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: heaters, CONF_DEVICES_READ: time.time()}
        )

    coordinator = ThermowattCoordinator(hass, entry, client, devices, store)
    if rate_limited is None:
        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryNotReady:
            # A rate limit on the first status read has already set the
            # coordinator's backoff and Repairs notice. Load and wait for it:
            # failing here would let Home Assistant's setup retry spend the
            # quota again every few minutes. Other errors keep that retry.
            if not coordinator.rate_limited:
                raise
            # The coordinator has already logged the warning.
            _LOGGER.debug(
                "Thermowatt is rate limiting this account; waiting %s before the next poll",
                coordinator.update_interval,
            )
    else:
        coordinator.async_start_rate_limited(rate_limited)

    # Imported here: these modules import this one.
    from .schedule import ThermowattScheduleCoordinator  # noqa: PLC0415
    from .stats import ThermowattStatsCoordinator  # noqa: PLC0415

    coordinator.stats = ThermowattStatsCoordinator(hass, entry, coordinator)
    coordinator.schedule = ThermowattScheduleCoordinator(hass, entry, coordinator)
    await coordinator.schedule.async_load()
    # Both are read after status polls, only when due: no timers.
    entry.async_on_unload(coordinator.async_add_listener(coordinator.stats.async_status_updated))
    entry.async_on_unload(coordinator.async_add_listener(coordinator.schedule.async_status_updated))

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator
    remove_listener = entry.add_update_listener(_async_update_listener)
    entry.async_on_unload(remove_listener)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, coordinator.async_stop))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on a real change; ignore this integration's own token saves.

    Real changes: options (Configure), the account or app version
    (Reconfigure), or tokens the coordinator didn't write itself (a new
    session from Reconfigure or re-authentication). The flows leave the
    reload to this listener, as Home Assistant 2026.12 requires.
    """
    coordinator: ThermowattCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None and coordinator.unloading:
        return  # saving the last tokens; the next setup reads the entry as it is
    if (
        coordinator is not None
        and coordinator.entry_snapshot == entry_snapshot(entry)
        and coordinator.persisted_tokens == stored_tokens(entry)
    ):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop polling, drop the Repairs notice, save the request log, close the HTTP session."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    # Before anything is written: a running request may still renew the tokens.
    await hass.data[DOMAIN][entry.entry_id].async_close()
    coordinator: ThermowattCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
    coordinator.async_clear_issue()
    # Now rather than after the save delay: a reload starts by reading it.
    await async_flush_request_log(coordinator.request_store, coordinator.client)
    if coordinator.schedule is not None:
        await coordinator.schedule.async_flush()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the entry's saved request log and schedules with it."""
    from .schedule import schedule_store  # noqa: PLC0415

    await request_log_store(hass, entry.entry_id).async_remove()
    await schedule_store(hass, entry.entry_id).async_remove()
