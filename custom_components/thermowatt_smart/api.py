"""Talks to Thermowatt's cloud service, the one behind the MyThermowatt app.

There is no published API: addresses, headers and field names are the ones
the app uses. Every method blocks (it uses `requests`), so Home Assistant
code calls them through `hass.async_add_executor_job`.

Rate-limit safety rules this client follows:
- It never sends a password login on its own. `login()` is only called
  explicitly (setup / config flow / reauth). A 401 during normal use triggers
  at most one token refresh; if that fails, ThermowattAuthError is raised and
  the caller must stop polling.
- Quota exhaustion raises ThermowattRateLimitError so the caller can back
  off. The API reports it either as HTTP 429 or, more often, as HTTP 200 with
  {"success": false, "error": "Daily request limit exceeded"}, so every 200
  body is checked too. Any other `success: false` body is a failure.
- A heater that has lost its Wi-Fi makes /status answer 200 with
  {"success": false, "error": "Water heater not found, check the Wi-Fi
  connection"}. The cloud is fine, so it raises
  ThermowattDeviceOfflineError: the caller marks that heater offline instead
  of backing off.
- The access token lasts about 30 minutes. When it is a JWT with an `exp`
  claim, it is refreshed shortly before it expires instead of after a 401:
  two requests (refresh + poll) instead of three (failed poll + refresh +
  retried poll). The 401 path stays as the fallback.
"""
from __future__ import annotations

import base64
from collections import deque
from collections.abc import Callable
import datetime
import json
import logging
import math
import threading
import time
from typing import Any

import requests

from .const import API_KEY, BASE_URL

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = 15
# Modes switched with a bodyless POST; manual and holiday carry a body.
_BARE_MODE_ENDPOINTS = {"eco": "/eco", "auto": "/auto", "off": "/off"}
HOLIDAY_DAYS = 30
# How the app identifies itself; the version is added per client.
_APP_IDENTITY = {"app": "MyThermowatt", "platform": "iOS", "lang": "en"}

# Request kinds counted for the "API requests (24 h)" sensor.
REQUEST_KINDS = ("status", "token_renewal", "login", "command", "device_list", "stats", "schedule")
_DAY = 86400


def _request_kind(method: str, url: str) -> str:
    endpoint = url.rsplit("/", 1)[-1]
    if endpoint == "status":
        return "status"
    if endpoint == "refresh":
        return "token_renewal"
    if endpoint == "login":
        return "login"
    if endpoint == "user-info":
        return "device_list"
    if endpoint == "stats":
        return "stats"
    if endpoint == "raw-temperatures" and method == "GET":
        return "schedule"
    return "command" if method == "POST" else "device_list"


# Never refresh early more than once per this many seconds, whatever the token
# says (guards against a wrong clock or an odd `exp`).
_MIN_EARLY_REFRESH_SPACING = 600


def _jwt_expiry(token: str | None) -> float | None:
    """The `exp` (Unix time) of a JWT, read without verifying it; else None."""
    if not token or token.count(".") != 2:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
    except (ValueError, TypeError, AttributeError):
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return float(exp)


class ThermowattApiError(Exception):
    """The cloud refused a request, answered with an error, or couldn't be reached."""


class ThermowattAuthError(ThermowattApiError):
    """Credentials/tokens rejected. Polling must stop until the user re-authenticates."""


class ThermowattDeviceOfflineError(ThermowattApiError):
    """The cloud answered, but this heater isn't connected to it (Wi-Fi down)."""


class ThermowattRateLimitError(ThermowattApiError):
    """HTTP 429, or a 200 body saying the daily request limit is exceeded."""

    def __init__(self, message: str, retry_after: float | None = None, daily: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        # True for the "Daily request limit exceeded" quota (reset time unknown).
        self.daily = daily


def _body_error(resp: requests.Response) -> str | None:
    """The error a 200 response carries in its body, or None if it's a success.

    Some command endpoints reply with an empty or non-JSON body; that is fine.
    """
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    if body.get("success") is False or body.get("error"):
        return str(body.get("error") or "unsuccessful response")
    return None


def _is_quota_error(error: str) -> bool:
    return "limit exceeded" in error.lower()


def _is_offline_error(error: str) -> bool:
    return "water heater not found" in error.lower()


def _retry_after(resp: requests.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class ThermowattClient:
    """One Thermowatt account: its session tokens and the requests made with them."""

    def __init__(
        self,
        email: str,
        password: str | None,
        device_uuid: str,
        app_version: str,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self._email, self._password = email, password
        # The app sends a per-install ID with every login; we keep one per entry.
        self._device_uuid = device_uuid
        # Sent as the app version; the cloud may refuse logins from old ones.
        self._app_version = app_version
        self._access_token, self._refresh_token = access_token, refresh_token
        # One HTTP session for all calls keeps connections (and any cookies
        # the service sets) alive. Its default headers stay empty: each call
        # passes its own, so worker threads never share mutable header state.
        self.session = requests.Session()
        # Serialises requests so a poll and a user command can't both hit a
        # 401 and race to refresh the same refresh token.
        self._lock = threading.Lock()
        self._closed = False
        # Refresh only this close to the token's expiry (slack for a clock
        # that differs from the server's). Refreshing a poll earlier would
        # cost more renewals: a request that finds the token expired renews
        # it first anyway, for the same two requests. So a 30-minute token
        # is renewed every third poll at 600 s (48 a day, not 72).
        self.refresh_margin: float = 120
        self._last_early_refresh: float = 0.0
        # (time, kind) of every request attempted in the last 24 h. Counted
        # before sending, so attempts that failed in transit are included.
        # Kept across restarts by the integration (export_request_log /
        # load_request_log); counting_since is when counting began.
        self._sent: deque[tuple[float, str]] = deque()
        self._sent_lock = threading.Lock()  # read from the event loop, written from workers
        self.counting_since: float = time.time()
        # Today's date for the holiday end date. The coordinator replaces it
        # with Home Assistant's time zone, which may differ from the host's.
        self.local_date: Callable[[], datetime.date] = datetime.date.today

    # ------------------------------------------------------------------ tokens

    @property
    def tokens(self) -> tuple[str | None, str | None]:
        return self._access_token, self._refresh_token

    @property
    def has_tokens(self) -> bool:
        return bool(self._access_token and self._refresh_token)

    def _base_headers(self, *, api_key: bool = False, serial: str | None = None) -> dict[str, str]:
        headers = {**_APP_IDENTITY, "version": self._app_version}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        if api_key:
            headers["x-api-key"] = API_KEY
        if serial:
            headers["seriale"] = serial
        return headers

    def _prune_sent(self, now: float) -> None:
        """Drop entries older than 24 h. Caller holds _sent_lock."""
        while self._sent and self._sent[0][0] <= now - _DAY:
            self._sent.popleft()

    def request_counts(self) -> dict[str, int]:
        """Requests attempted in the last 24 h, by kind, plus "total"."""
        with self._sent_lock:
            self._prune_sent(time.time())
            kinds = [kind for _, kind in self._sent]
        counts = dict.fromkeys(REQUEST_KINDS, 0)
        for kind in kinds:
            counts[kind] = counts.get(kind, 0) + 1
        counts["total"] = sum(counts.values())
        return counts

    def export_request_log(self) -> dict[str, Any]:
        """The last 24 h of requests, for saving across restarts."""
        with self._sent_lock:
            self._prune_sent(time.time())
            sent = [[at, kind] for at, kind in self._sent]
        return {"counting_since": self.counting_since, "sent": sent}

    def load_request_log(self, saved: Any) -> None:
        """Add a saved log (from export_request_log) to this client's.

        Malformed entries, unknown kinds and times in the future (a clock
        change) are skipped. Call before the first request.
        """
        if not isinstance(saved, dict):
            return
        now = time.time()
        entries: list[tuple[float, str]] = []
        sent = saved.get("sent")
        for item in sent if isinstance(sent, list) else []:
            if not (isinstance(item, (list, tuple)) and len(item) == 2):
                continue
            at, kind = item
            if (
                isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
                and now - _DAY < at <= now and kind in REQUEST_KINDS
            ):
                entries.append((float(at), kind))
        since = saved.get("counting_since")
        with self._sent_lock:
            merged = sorted([*entries, *self._sent])
            self._sent = deque(merged)
            if (
                isinstance(since, (int, float)) and not isinstance(since, bool)
                and math.isfinite(since) and since <= now
            ):
                self.counting_since = min(self.counting_since, float(since))

    def _send(self, method: str, url: str, headers: dict[str, str], **kwargs) -> requests.Response:
        now = time.time()
        with self._sent_lock:
            self._prune_sent(now)
            self._sent.append((now, _request_kind(method, url)))
        try:
            return self.session.request(method, url, headers=headers, verify=True, timeout=_TIMEOUT, **kwargs)
        except requests.RequestException as err:
            raise ThermowattApiError(f"Network error calling {url}: {err}") from err

    @staticmethod
    def _parse_tokens(resp: requests.Response) -> tuple[str, str]:
        tokens = resp.json()["result"]
        return tokens["accessToken"], tokens["refreshToken"]

    # ------------------------------------------------------------------ auth

    def login(self) -> None:
        """Password login. Only call this from setup, config flow or reauth."""
        if not self._password:
            raise ThermowattAuthError("No password available; re-authentication required")
        with self._lock:
            credentials = dict(username=self._email, password=self._password, device_id=self._device_uuid)
            resp = self._send("POST", f"{BASE_URL}/login", self._base_headers(api_key=True), json=credentials)

            if resp.status_code == 429:
                raise ThermowattRateLimitError("Login rate limited (HTTP 429)", _retry_after(resp))
            if resp.status_code == 200 and (error := _body_error(resp)):
                if _is_quota_error(error):
                    raise ThermowattRateLimitError(f"Login refused: {error}", daily=True)
                raise ThermowattAuthError(f"Login refused: {error}")
            if resp.status_code in (400, 401, 403):
                hint = "check the email and password, and the app version set for this account"
                raise ThermowattAuthError(f"Login rejected (HTTP {resp.status_code}): {hint}")
            if resp.status_code != 200:
                raise ThermowattApiError(f"Login failed with HTTP {resp.status_code}")
            self._store_tokens(resp, on_error=ThermowattApiError)

    def _refresh_locked(self) -> bool:
        """Try to refresh the access token once. Caller must hold the lock.

        False means the cloud refused the refresh token (the session is
        dead). A server error (5xx) says nothing about the session, so it
        raises ThermowattApiError instead: the caller backs off and tries
        again later rather than asking the user to sign in again.
        """
        if self._refresh_token is None or self._refresh_token == "":
            return False
        body = dict(username=self._email, refreshToken=self._refresh_token)
        resp = self._send("POST", f"{BASE_URL}/refresh", self._base_headers(api_key=True), json=body)
        if resp.status_code == 429:
            raise ThermowattRateLimitError("Token refresh rate limited (HTTP 429)", _retry_after(resp))
        if resp.status_code == 200 and (error := _body_error(resp)):
            if _is_quota_error(error):
                raise ThermowattRateLimitError(f"Token refresh refused: {error}", daily=True)
            _LOGGER.debug("Token refresh refused: %s", error)
            return False
        if resp.status_code == 200:
            # A 200 without readable tokens (e.g. a gateway's error page) is
            # not a refusal either: transient, like a 5xx.
            return self._store_tokens(resp, on_error=ThermowattApiError)
        if resp.status_code >= 500:
            raise ThermowattApiError(f"Token refresh failed: HTTP {resp.status_code}")
        _LOGGER.debug("Token refresh failed: HTTP %s", resp.status_code)
        return False

    def _store_tokens(self, resp: requests.Response, on_error: type[Exception] | None) -> bool:
        """Keep the tokens a login/refresh reply carries.

        A reply without them raises `on_error`, or returns False when it's None.
        """
        try:
            access, refresh = self._parse_tokens(resp)
            if not all(isinstance(token, str) and token for token in (access, refresh)):
                raise ValueError("empty tokens")  # keep the ones we have
            self._access_token, self._refresh_token = access, refresh
        except (KeyError, ValueError, TypeError) as err:
            if on_error is None:
                return False
            raise on_error(f"Sign-in reply without tokens: {err}") from err
        return True

    # ------------------------------------------------------------------ requests

    def close(self) -> None:
        """Wait for a running request, then send no more. The tokens are final after this."""
        with self._lock:
            self._closed = True
        self.session.close()

    def _refresh_early_locked(self) -> None:
        """Refresh before expiry if the token says it's due. Caller holds the lock.

        A failed refresh is not fatal: the request goes ahead with the current
        token and the 401 path handles it. A rate limit propagates, so nothing
        more is sent while the quota is exhausted.

        Once the token has expired, the request could only get a 401 and a
        second refresh, so the outcome of this one stands: a refusal raises
        ThermowattAuthError, a server error ThermowattApiError. The spacing
        doesn't apply then, since the 401 path would refresh anyway.
        """
        expiry = _jwt_expiry(self._access_token)
        if expiry is None:
            return
        now = time.time()
        if expiry - now > self.refresh_margin:
            return
        expired = expiry <= now
        if not expired and now - self._last_early_refresh < _MIN_EARLY_REFRESH_SPACING:
            return
        self._last_early_refresh = now
        try:
            refreshed = self._refresh_locked()
        except ThermowattRateLimitError:
            raise
        except ThermowattApiError as err:
            if expired:
                raise
            _LOGGER.debug("Early token refresh failed (%s); continuing with the current token", err)
            return
        if refreshed:
            _LOGGER.debug("Refreshed the access token %.0f s before it expired", expiry - now)
        elif expired:
            raise ThermowattAuthError("Session expired and token refresh failed")
        else:
            _LOGGER.debug("Early token refresh failed; continuing with the current token")

    def _request(self, method: str, endpoint: str, *, serial: str | None = None, **kwargs: Any) -> requests.Response:
        """A request with the session token (and serial header); errors raise."""
        url = BASE_URL + endpoint
        extra_headers = kwargs.pop("headers", None) or {}

        with self._lock:
            if self._closed:
                raise ThermowattApiError("The integration is unloading")
            if not self.has_tokens:
                raise ThermowattAuthError("Not logged in")

            self._refresh_early_locked()

            resp = self._send(method, url, {**self._base_headers(serial=serial), **extra_headers}, **kwargs)

            if resp.status_code == 401:
                # One refresh, one retry. Never fall back to a password login
                # here: a loop of logins is what gets accounts locked.
                if not self._refresh_locked():
                    raise ThermowattAuthError("Session expired and token refresh failed")
                resp = self._send(method, url, {**self._base_headers(serial=serial), **extra_headers}, **kwargs)
                if resp.status_code == 401:
                    raise ThermowattAuthError("Still unauthorised after token refresh")

        if resp.status_code == 429:
            raise ThermowattRateLimitError(f"{method} {endpoint} rate limited (HTTP 429)", _retry_after(resp))
        if resp.status_code != 200:
            raise ThermowattApiError(f"{method} {endpoint} failed: HTTP {resp.status_code}")
        if error := _body_error(resp):
            if _is_quota_error(error):
                raise ThermowattRateLimitError(f"{method} {endpoint} refused: {error}", daily=True)
            if _is_offline_error(error):
                raise ThermowattDeviceOfflineError(f"{method} {endpoint}: {error}")
            raise ThermowattApiError(f"{method} {endpoint} refused: {error}")
        return resp

    @staticmethod
    def _result(resp: requests.Response) -> Any:
        try:
            body = resp.json()
        except ValueError as err:
            raise ThermowattApiError(f"Invalid JSON from {resp.url}") from err
        return body.get("result", {}) if isinstance(body, dict) else {}

    def list_devices(self) -> list[dict[str, Any]]:
        """The heaters this account can see (its own and ones shared with it)."""
        result = self._result(self._request("GET", "/user-info"))
        return (result.get("termostati") or []) if isinstance(result, dict) else []

    def get_status(self, serial: str) -> dict[str, Any]:
        result = self._result(self._request("GET", "/status", serial=serial))
        # An empty or partial result is not a reading; never show it as one.
        if not isinstance(result, dict) or "T_Avg" not in result:
            raise ThermowattApiError(f"/status for {serial} returned no readings")
        return result

    def set_temperature(self, serial: str, temp_c: int) -> None:
        """Manual mode at this temperature (the only way the API sets one)."""
        self._request("POST", "/manual", serial=serial, json={"T_SetPoint": temp_c})

    def set_mode(self, serial: str, mode: str, current_setpoint: int | None = None) -> None:
        """Switch modes the way the app's mode buttons do.

        Manual needs a temperature, so it gets the last manual setpoint;
        without one it is refused rather than guessed.
        Holiday needs an end date; it is set 30 days ahead and the heater
        stays in holiday until another mode is chosen. The others are bare
        POSTs (the app sends them with an empty text body).
        """
        if mode == "manual":
            if current_setpoint is None:
                raise ValueError("Manual mode needs a setpoint")
            self.set_temperature(serial, current_setpoint)
            return
        if mode == "holiday":
            self.set_holiday(serial, self.local_date() + datetime.timedelta(days=HOLIDAY_DAYS))
            return
        if mode not in _BARE_MODE_ENDPOINTS:
            raise ValueError(f"Not a Thermowatt mode: {mode!r}")
        self._request(
            "POST", _BARE_MODE_ENDPOINTS[mode], serial=serial,
            headers={"Content-Type": "text/plain"}, data="",
        )

    def set_holiday(self, serial: str, end_date: datetime.date) -> None:
        """Holiday mode until this date; then the heater returns to its previous mode."""
        self._request("POST", "/holiday", serial=serial, json={"end_date": end_date.isoformat()})

    def get_stats(self, serial: str, mode: str) -> dict[str, Any]:
        """The heater's heating records, as the app's consumption page reads them.

        `mode` is "last" (the current period) or "prev" (the previous one)
        followed by "day", "month" or "year", sent as a header. The answer's
        `data` holds minutes of heating per hour, day or month.
        """
        result = self._result(self._request("GET", "/stats", serial=serial, headers={"mode": mode}))
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ThermowattApiError(f"/stats for {serial} returned no data")
        return result

    def get_schedule(self, serial: str) -> list[list[int]]:
        """The auto schedule: 7 days (Monday first) of 24 hourly temperatures in °C."""
        result = self._result(self._request("GET", "/auto/raw-temperatures", serial=serial))
        days = parse_schedule(result)
        if days is None:
            raise ThermowattApiError(f"/auto/raw-temperatures for {serial} returned no schedule")
        return days

    def set_schedule(self, serial: str, days: list[list[int]], minute_of_week: int) -> None:
        """Save the whole auto schedule, as the app's schedule editor does.

        `minute_of_week` is the heater's local time (Monday 00:00 = 0), which
        the app sends with every save. The heater follows within a couple of
        minutes; the cloud's copy (get_schedule) shows it only some minutes later.
        """
        if parse_schedule({"Time_prg": "0", **_schedule_fields(days)}) is None:
            raise ValueError("A schedule is 7 days of 24 temperatures from 0 to 99 °C")
        body = {"Time_prg": str(int(minute_of_week)), **_schedule_fields(days)}
        self._request("POST", "/auto/raw-temperatures", serial=serial, json=body)

    def set_comfort(self, serial: str, temp_c: int) -> None:
        """T comfort, kept outside the scheduled hours (sent before the schedule, as the app does)."""
        self._request("POST", "/tcomfort", serial=serial, json={"tcomfort": int(temp_c)})


def _schedule_fields(days: list[list[int]]) -> dict[str, str]:
    return {f"DayPrg_{d}": "".join(f"{int(v):02d}" for v in hours) for d, hours in enumerate(days)}


def parse_schedule(result: Any) -> list[list[int]] | None:
    """DayPrg_0..6 (48 digits each: 24 two-digit °C) -> 7 lists of 24 ints; None if malformed."""
    if not isinstance(result, dict):
        return None
    days = []
    for d in range(7):
        text = result.get(f"DayPrg_{d}")
        if not isinstance(text, str) or len(text) != 48 or not text.isascii() or not text.isdigit():
            return None
        days.append([int(text[i:i + 2]) for i in range(0, 48, 2)])
    return days
