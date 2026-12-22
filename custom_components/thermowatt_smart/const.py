"""Shared names and numbers for the Thermowatt Smart integration."""
from typing import Final

DOMAIN: Final = "thermowatt_smart"

# The cloud service and the key every copy of the MyThermowatt app sends on
# login and token refresh. It identifies the app, not a user, so it isn't a
# secret of anyone's account.
BASE_URL: Final = "https://myapp-connectivity.com/api/v1"
API_KEY: Final = "YVjArWssxKH631jv1dnnWOTr6gijsSAGz7rQJ4hJoUNRffxYvbQaMbePBEZalena"

# App version reported to the cloud; stored per entry, changeable in Reconfigure.
CONF_APP_VERSION: Final = "app_version"
DEFAULT_APP_VERSION: Final = "3.16"  # MyThermowatt version as of 2026-11

# The vendor's daily request quota is undocumented. Other projects measured a
# "Daily request limit exceeded" rejection after ~469 requests in a UTC day,
# and two rejections in three days at 60 s polling (~1,500/day). The app
# shares the same quota. Reading status more often than every 10 minutes
# isn't needed, so the default is 600 s (~144 polls/day plus token
# refreshes; owner's choice 2026-12-15). The 240 s minimum stays for those
# who choose it: even then worst-case volume stays under ~460/day. Saved
# values below the minimum are raised.
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_INTERVAL = 600  # seconds
MIN_POLL_INTERVAL = 240
MAX_POLL_INTERVAL = 3600
# Backoff ceilings: transient errors / HTTP 429, and an exhausted daily quota
# (reset time unknown; one probe an hour costs at most 24 requests a day).
MAX_BACKOFF_INTERVAL = 900
QUOTA_BACKOFF_INTERVAL = 3600
# The longest Retry-After that is followed (a sanity limit).
MAX_RETRY_AFTER = 86400
# After an accepted command the cloud keeps reporting the old state for a few
# seconds (seen: 2-6 s). A poll inside this window that doesn't show the
# command yet keeps the commanded values. Shorter than MIN_POLL_INTERVAL, so
# it holds back at most one scheduled poll; a command the heater didn't apply
# shows on the poll after that.
COMMAND_HOLD_SECONDS = 90
# A command asking for what the heater already shows is skipped (nothing
# sent) only if that state is known to be current: read by a poll or set by
# our own command at most this long ago. Anything older may miss a change
# made in the app, so the command goes ahead.
FRESH_READING_SECONDS = 120

# Keys under which tokens are persisted in the config entry, so a restart
# refreshes the session instead of sending a new password login.
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DEVICE_UUID = "device_uuid"
# Heater list (serial, name, type) from the last successful /user-info, so a
# restart while rate limited can still set up and wait instead of reauth.
CONF_DEVICES = "devices"
# When the heater list was last read from /user-info (epoch seconds). A
# restart within DEVICES_MAX_AGE reuses the saved list instead of reading it.
CONF_DEVICES_READ = "devices_read"
DEVICES_MAX_AGE: Final = 7 * 86400

# Cmd is a bit field: bit 0 = on, the other bits = mode family. The same
# family with bit 0 cleared means the heater is off (e.g. 8 = turned off from
# manual, 16 = from auto, 64 = from holiday; 8 and 16 seen on real heaters).
CMD_ON_BIT = 1
HOLIDAY_CMD = 64  # the holiday family
CMD_FAMILIES = {
    2: "eco",  # 3 when on
    8: "manual",  # 9 when on
    16: "auto",  # 17 when on
    HOLIDAY_CMD: "holiday",  # 65 when on
}
# The furthest return date the holiday date entity accepts (a typo guard;
# the app's own limit isn't known).
MAX_HOLIDAY_DAYS = 365
# Off, then the families in Cmd bit order: the order shown in the UI.
OPERATION_MODES = ["off", *CMD_FAMILIES.values()]

# WaterHeaterSts bit 0x20: the thermostat's knob is in its Wi-Fi ("OPK")
# position, so the heater accepts remote commands. Without it the app goes
# read-only, and so does the integration.
REMOTE_CONTROL_BIT = 0x20
# WaterHeaterSts bit 0: the element is heating.
HEATING_BIT = 0x01

# Used only when /status lacks the heater's own T_set_min / T_set_max
# (20 / 70 on a Thermann Smart Electric).
MIN_TEMP, MAX_TEMP = 20, 70

# The request log behind the "API requests (24 h)" sensor is kept across
# restarts in Home Assistant's storage, one file per entry. It is written this
# many seconds after the last change (and at shutdown and unload).
REQUEST_LOG_VERSION: Final = 1
REQUEST_LOG_SAVE_DELAY: Final = 60

# Heating element power for the estimated energy sensor (options flow).
# The default is the owner's choice (2026-12-12); the range keeps the
# energy total sensible (it must never decrease).
CONF_ELEMENT_KW: Final = "element_kw"
DEFAULT_ELEMENT_KW: Final = 3.0
MIN_ELEMENT_KW: Final = 0.5
MAX_ELEMENT_KW: Final = 10.0

# The heater's own heating records (/stats, minutes of heating per day) for
# the cloud energy sensor. Read after a status poll, at most hourly and only
# if a poll has seen the element heating since the last read; otherwise
# every 12 hours (short heats can fall between polls; the records add up,
# so a late read still counts them). An idle day costs 2 requests per
# heater, a day with heating a few more. The records are filled in within
# the hour.
STATS_MIN_INTERVAL: Final = 3600
STATS_FALLBACK_INTERVAL: Final = 12 * 3600

# The auto schedule (/auto/raw-temperatures). Kept across restarts; read
# again after SCHEDULE_MAX_AGE, or (at most hourly) when /status's Tmsch
# no longer matches it (edited in the app). After our own write the
# cloud's copy lags for minutes, so for SCHEDULE_SETTLE our copy wins:
# no read then. A write reads first unless our copy is fresh
# (SCHEDULE_FRESH), so an edit made in the app isn't overwritten.
SCHEDULE_MAX_AGE: Final = 24 * 3600
SCHEDULE_RECHECK: Final = 3600
SCHEDULE_SETTLE: Final = 15 * 60
SCHEDULE_FRESH: Final = 5 * 60
SCHEDULE_STORE_VERSION: Final = 1
