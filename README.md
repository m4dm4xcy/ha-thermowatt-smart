# Thermowatt Smart for Home Assistant

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://hacs.xyz)
[![GitHub release](https://img.shields.io/github/v/release/m4dm4xcy/ha-thermowatt-smart)](https://github.com/m4dm4xcy/ha-thermowatt-smart/releases)

Control and monitor Wi-Fi water heaters built on Thermowatt's smart
electronics, such as the **Thermann Smart Electric** sold in Australia, from
Home Assistant. It uses the same cloud service as the MyThermowatt / Thermann
Control app, so there is nothing else to install: no add-on, no MQTT broker.

- Set up from the UI; no YAML.
- Your password signs in once and is **never stored**. Home Assistant keeps
  only the session tokens, in `.storage/core.config_entries` (plain JSON), so
  treat Home Assistant backups as sensitive.
- Polls gently and backs off when the cloud says no, so it doesn't use up the
  account's daily request quota (see [Polling and rate limits](#polling-and-rate-limits)).
- All requests go over verified HTTPS.

## Installation

### HACS (recommended)

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=m4dm4xcy&repository=ha-thermowatt-smart&category=integration)

1. In HACS, search for **Thermowatt Smart** (or use the button above).
2. Select it, choose **Download**, then restart Home Assistant.

HACS notifies you when a new [release](https://github.com/m4dm4xcy/ha-thermowatt-smart/releases) is available.

<details>
<summary>If it doesn't show up in the search: add it as a custom repository</summary>

1. In HACS, open the ⋮ menu -> **Custom repositories**.
2. Add `https://github.com/m4dm4xcy/ha-thermowatt-smart`, category **Integration**.
3. Search for **Thermowatt Smart**, download it and restart Home Assistant.

</details>

### Manually

Copy `custom_components/thermowatt_smart/` from the [latest release](https://github.com/m4dm4xcy/ha-thermowatt-smart/releases/latest) into your `config/custom_components/` folder and restart Home Assistant.

## Setup

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=thermowatt_smart)

Go to **Settings -> Devices & services -> Add integration**, pick
**Thermowatt Smart**, and sign in with the email and password you use in the
app.

The form also has an **App version** field. Leave it as it is unless sign-in
fails: the cloud can refuse logins that claim an outdated app, so then enter
the version shown in your app's settings.

### A separate account for Home Assistant (recommended)

The app can share a heater with another account. Giving Home Assistant its
own account keeps a lockout or rate limit caused by Home Assistant away from
the account you use in the app, and probably gives Home Assistant its own
daily request quota.

1. Create a second account in the app and share the heater with it. Sign in
   with it once and check it can change the mode and temperature.
2. In Home Assistant: **Settings -> Devices & services -> Thermowatt Smart ->
   ⋮ -> Reconfigure**, and sign in with the new account.

Reconfigure keeps everything: entities, names, areas, settings and the energy
total. It refuses an account that doesn't have the heater. You can also use it
to enter a new password or app version for the same account.

### Options

Under **Configure**:
- **Heating element power (kW)** - 0.5-10, default 3; used for the estimated power and energy sensors.
- **Poll interval (seconds)** - 240-3600, default 600. See [Polling and rate limits](#polling-and-rate-limits).

## What you get

One device per heater on your account, with:

**Water heater**
- Current and target temperature, with the allowed range read from the heater
  itself (20-70 °C on a Thermann Smart Electric).
- Operation modes: Off, Eco, Manual, Auto, Holiday (`off`, `eco`, `manual`,
  `auto`, `holiday` in automations). "Off" is recognised whichever mode the
  heater was turned off from.
- The target temperature is what the heater is aiming for **right now**: your
  setpoint in manual; in auto, the schedule temperature during scheduled hours
  and the "T comfort auto" temperature outside them.
- The temperature can only be set in **manual** mode. The Thermowatt cloud
  sets the temperature through manual mode, so setting it in any other mode
  would also take the heater off its schedule. In another mode,
  `water_heater.set_temperature` is refused unless it also asks for manual
  (`operation_mode: manual`); any other `operation_mode` is refused. The
  auto schedule and its temperatures have their own entities (see **Auto
  schedule** below).
- The heater takes whole degrees, so the controls move in 1 °C steps. A
  value with decimals from an automation is rounded, halves up (44.5 becomes
  45).
- To switch to manual at a new temperature (from off, auto or any other
  mode), use one `water_heater.set_temperature` call with
  `operation_mode: manual`. It is a single request that turns the heater on
  in manual at that temperature, so the heater never runs at the previous
  setpoint first:
  ```yaml
  action: water_heater.set_temperature
  target:
    entity_id: water_heater.thermann
  data:
    temperature: 35
    operation_mode: manual
  ```
  Calling `set_operation_mode: manual` and then `set_temperature` also works,
  but costs two requests and runs at the old setpoint in between.
- Commands for a heater are sent one at a time. If an automation is stopped
  or restarted while its command is being sent, that command still finishes
  and the next one waits for it.
- Commands are refused while the heater is in **read-only mode**: the knob
  on its thermostat has to be in the Wi-Fi (OPK) position for remote control,
  as in the app. The **Remote control** sensor shows which position it is in.
- Switching to manual uses the manual setpoint the heater reports. If it
  hasn't reported one yet, the switch is refused rather than sending a guessed
  temperature; try again after the next update or switch in the app.
- Changes show in Home Assistant as soon as the cloud accepts them. For 90
  seconds after a command, a poll that still shows the old state (the cloud
  takes a few seconds to catch up) doesn't undo it; after that, polls show
  what the heater actually reports, so a change the heater didn't apply is
  corrected. In eco, auto and holiday the target temperature updates at the
  next poll, because it comes from the heater.
- Attributes: `manual_setpoint`, `scheduled_temperature` (auto, during
  scheduled hours), `frost_protection_temperature` (the antifreeze target),
  plus `boost_temperature` on heaters with boost and `demand_response_status`
  on heaters with demand response (Australia), as the app shows them.

**Sensors**
- **Temperature** - current water temperature.
- **Errors** - the heater's active error codes, such as `E2` or `A2, E4`, or
  `OK` when there are none. The `errors` attribute describes each one, for
  example "E2: Upper temperature probe short-circuited". E codes clear by
  themselves once the cause goes away (E4 is a warning: heating continues);
  A codes stay until a technician resets the thermostat, shown by the
  `needs_reset` attribute.
- **Power** - estimated power in W: the element power (set under Configure)
  while the heater reports heating, 0 W otherwise. No meter is involved; it
  changes at polls, so it can lag the element by up to one poll interval.
- **Energy** - kWh from the heater's own heating records (the minutes the
  element was on, as the app's consumption page shows them) x element power
  (set under Configure). Short heats between polls count too, so this is the
  one to use on the Energy dashboard. It updates when the records
  are read: within about an hour after heating, otherwise every 12 hours.
  Its very first reading only sets the starting point (heating before it
  isn't added), so it shows 0 kWh at first and counts from the next
  reading. A restart doesn't reset it.
- **Estimated energy** (disabled by default) - kWh from the heating flag at
  each poll x element power. It updates at every poll and needs no extra
  requests, but misses heats shorter than the poll interval, and after an
  outage it can under-count but never over-count. Over a week it agrees with
  Energy within about 1%. Existing installs keep it enabled (with its old
  entity ID); disable it if you don't need it.
- **Ambient temperature** (diagnostic).
- **Wi-Fi signal** in dBm (diagnostic, disabled by default).

Disabled entities can be turned on from the device page. Entities from an
earlier version keep whatever setting they had.
- **API requests (24 h)** (diagnostic) - requests this integration sent to the
  Thermowatt cloud in the last 24 hours, split into status polls, token
  renewals, logins, commands, device-list fetches, heating-record reads
  (`stats`) and schedule reads (`schedule`). Counted locally, so it
  costs nothing, and kept across restarts (`counting_since`, `full_day`
  attributes). It stays available while polls fail.
- **Time remaining** in minutes (diagnostic, disabled by default) - appears
  to be the heater's estimate of the time left to reach the target while
  heating; 0 when idle. Its meaning isn't confirmed.

**Holiday until** - the date holiday mode ends, shown while the heater is in
holiday mode; on that date it returns to its previous mode. Setting a date
(tomorrow up to a year ahead) puts the heater in holiday mode until then.
Choosing Holiday as the operation mode instead sets a return date 30 days
ahead.

**Auto schedule** (settings on the device page), as in the app: the hours each
day when the heater heats to the scheduled temperature; all other hours it
keeps the comfort temperature. Used in auto mode, and can be edited in any
mode.
- **Schedule 1 Monday** ... **Schedule 7 Sunday** - that day's on hours, like
  `06-07, 12-18` (each range ends when heating stops: 12-18 is 12:00 to
  18:00), or `off` for none. A single hour like `20` means 20:00 to 21:00.
  At least one hour of the week must stay off.
- **Scheduled temperature** - the temperature of the on hours.
- **Comfort temperature** - kept outside the on hours; must be below the
  scheduled temperature.

The heater follows a change within about two minutes. The app can take
several minutes longer to show it (it keeps its own copy). An edit made in
the app shows here within a day, or within an hour if it changes the
scheduled temperature. Before changing the schedule, Home Assistant reads it
first (unless its copy is only minutes old), so edits made in the app aren't
overwritten.

**Binary sensors**
- **Heating** - Heating while the element is on, Idle otherwise; raw device flags in the
  `status_flags` attribute.
- **Boost** - boost is running. Disabled by default: only some thermostat
  models have boost (the app doesn't offer it on others).
- **Fault** (diagnostic) - on when the heater reports an error code (see
  **Errors** for which); the raw codes are in the attributes.
- **Anti-legionella cycle** (diagnostic) - on while the heater runs its
  antibacterial cycle, heating to about 70 °C whatever the mode (even off).
- **Remote control** (diagnostic) - on while the knob on the thermostat is in
  the Wi-Fi (OPK) position. Off means read-only: the heater follows its knob
  and commands from Home Assistant are refused.
- **High ambient pause** (diagnostic) - heating is paused because it's too hot
  around the heater. It resumes by itself, so it isn't counted as a fault.
- **Online** (diagnostic) - off while the Thermowatt cloud reports the heater
  as not connected ("Water heater not found", usually its Wi-Fi is down).
  Meanwhile the heater's other entities are unavailable, the energy sensor
  counts nothing, and polling carries on at the normal interval. The same
  goes for a heater the cloud gives no readings for while another heater on
  the account answers, except that Online is then unavailable too.

The device page shows the heater and Wi-Fi module firmware versions and offers
**Download diagnostics** for bug reports (email, tokens, serial numbers and
names are removed).

Everything except Energy and the auto schedule comes from one
`/status` request per heater per poll; extra entities don't add requests.
Energy adds 2 to about 10 requests a day per heater, the schedule about
1 (see below).

## Polling and rate limits

Thermowatt's cloud has an undocumented **daily request quota**, shared with
the app. Other projects saw a "Daily request limit exceeded"
rejection after about **470 requests in a day**, and repeated rejections when
polling every 60 s (~1,500 requests a day). This integration:

- Polls `/status` once per heater every **10 minutes** by default: about 200
  requests a day including token renewals, leaving room for the app.
  Configurable from 240 to 3600 s; 600 s or more is recommended. If you
  never changed the interval, updating moves you from 5 to 10 minutes; a
  saved interval is kept.
- Renews the session token only in its last minutes (it lasts about 30
  minutes), just before the request that needs it: one renewal every third
  poll at 10 minutes, and never a rejected request first.
- Reads the heating records for Energy only when there can be something
  new: at most once an hour, and only if a poll has seen the element heating
  since the last read; otherwise once every 12 hours to catch short heats.
  Nothing is lost by reading late. Not right after a restart, and never while
  the account is rate limited.
- Reads the auto schedule once a day (sooner only if the heater reports a
  different scheduled temperature), and keeps it across restarts. If a
  heater has no schedule or heating records to read, it is asked less and
  less often, down to once a day.
- Limits `homeassistant.update_entity`: a poll asked for that way is ignored
  within 4 minutes of the last one, or during the longer wait after an error.
  Energy is never read this way.
- Reads the heater list once when set up and then at most once a week; a
  restart reuses the saved list. Reconfigure and re-authentication read it
  again.
- Recognises quota exhaustion however the cloud reports it: HTTP 429, or the
  more common HTTP 200 reply `{"success": false, "error": "Daily request limit
  exceeded"}`. Any other `success: false` reply counts as a failure too.
- After the daily quota runs out, checks **once an hour** until it resets,
  logs a warning and shows a notice under **Settings -> Repairs**, which clears
  itself when readings resume. Other errors back off by doubling up to 15
  minutes, or as long as the cloud asks with `Retry-After`. Polling returns to normal after the next
  good reading.
- Refuses commands while the account is rate limited (nothing is queued or
  retried later), so they don't spend more of the quota. A command the cloud
  refuses for that reason starts the same pause.
- Doesn't poll after a command: the cloud still reports the old state for a
  while, so a poll would cost a request and show stale values.
- Sends nothing when a command asks for what the heater already shows (the
  same mode, setpoint, holiday date, schedule hours or temperature), so
  automations that repeat themselves don't spend the quota. The mode,
  setpoint and holiday date are only compared with a reading from the last
  2 minutes or with Home Assistant's own command from that time; with
  anything older (the app may have changed something), or after a command
  that failed, the command is sent. The schedule is compared after reading it again if needed.
- If Home Assistant restarts while the account is rate limited, the
  integration still starts with the heaters it knew, shows the entities as
  unavailable and waits, without asking for your password.
- Never sends a password login on its own, and keeps the session across
  restarts. Cloud outages and server errors are retried with the backoff
  above. Only if the cloud refuses to renew the session does polling stop and
  Home Assistant show a **Re-authenticate** prompt.

If your account was locked, wait until you can sign in to the app again before
re-authenticating. If the app warns about the daily limit, raise the poll
interval and keep the app closed when you're not using it: it refreshes about
every 20 s while open.

## Known limitations

- It needs the internet: when Thermowatt's cloud or your connection is down,
  Home Assistant can't reach the heater, just like the app.
- Thermowatt doesn't publish this API; the integration does what the app does.
  If Thermowatt changes it, things can stop working without warning. If
  sign-in starts failing after an app update, enter the new app version under
  **Reconfigure**.
- Boost can't be changed from Home Assistant yet; use the app.

Report problems in [this repository's issues](https://github.com/m4dm4xcy/ha-thermowatt-smart/issues).
Report security problems privately instead; see [SECURITY.md](SECURITY.md).
Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

This project builds on
[waterheater-dev/ha-thermowatt-heater](https://github.com/waterheater-dev/ha-thermowatt-heater),
the original add-on that reverse-engineered the Thermowatt cloud API, and
[MitchellSaunders/ha-thermann](https://github.com/MitchellSaunders/ha-thermann),
which ported it to a native integration. It has since been rewritten from the
ground up.

Thermowatt and its logo are trademarks of Thermowatt S.p.A., used only to
identify the heaters this integration works with. This is an independent
project, not made, supported or endorsed by Thermowatt, Thermann, Rheem or
Ariston.

## License

[MIT](LICENSE). The Thermowatt logo in `custom_components/thermowatt_smart/brand/`
is Thermowatt's trademark and is not covered by the licence.
