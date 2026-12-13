# Board 2: MeshCore power-save firmware

Board 2 (MeshCore WiFi companion, solar roof box) was draining its 3000 mAh
cell every night: WiFi held on 24/7 (~80-100 mA) against a panel that got
about an hour of sun. This is a small local patch on MeshCore
**companion-v1.18.0** that keeps WiFi but stops it running all the time.
Added 2026-10-21.

## What it does

| Battery (smoothed) | Behaviour |
|---|---|
| >= 3.95 V (charging / full) | WiFi always on, same as before |
| below 3.88 V | WiFi on **5 min every 30 min**; LoRa always on; MCU light-sleeps between packets while WiFi is off |
| below 3.40 V for a minute | **Hibernate** (deep sleep) for 1 h, then recheck; stays asleep until a wake reads >= 3.60 V |

- Messages that arrive while WiFi is off wait in the board's **offline queue
  (256 messages, RAM)**. The dashboard drains them at the next WiFi window.
  The queue is lost if the board hibernates or reboots.
- **External power (added 2026-12-12):** the board can't sense USB/solar
  directly, so it infers it. For 30 min after a normal power-on
  (`PS_BOOT_GRACE_MINS`), and whenever the smoothed battery voltage has risen
  >= 15 mV over 5 min (charging), WiFi stays on and the hibernate is blocked.
  A fall of >= 10 mV over 5 min clears "charging". Before this, plugging in a
  flat cell hibernated the board within a minute even on a wall charger.
- A normal power-on always boots (only a hibernate wake goes back to sleep),
  so USB flashing still works. Readings below 2.5 V are treated as "no cell"
  (USB only) and keep WiFi on.
- Thresholds and timings are `#define`s at the top of the patch
  (`PS_WIFI_WINDOW_MINS`, `PS_WIFI_PERIOD_MINS`, `PS_ALWAYS_ON_MV`, ...);
  override with `-D` in the env below.

Rough draw: ~80-100 mA always-on → ~20-25 mA averaged on the schedule.

## Where the code is

- Source: `C:\Code\Radio\firmware\MeshCore`, branch `power-save` (from tag
  `companion-v1.18.0`). Patch is all in `examples/companion_radio/main.cpp`,
  guarded by `POWER_SAVE` (search "POWER SAVE").
- Build env: `Heltec_v3_companion_radio_wifi_ps` in
  `variants/heltec_v3/platformio.ini`. WiFi credentials come from the
  `MC_WIFI_SSID` / `MC_WIFI_PWD` environment variables, never a file. They are
  passed as `PS_WIFI_SSID` / `PS_WIFI_PWD` and swapped in at the top of
  main.cpp. (The first version used `-UWIFI_SSID` then `-D WIFI_SSID=...`, but
  PlatformIO emits all `-U` flags after the `-D`s, so the SSID compiled in
  blank and the board booted with "WiFi: wifi disabled". Fixed 2026-10-23.)
- To check a build: the SSID should appear as plain text in `firmware.bin`.

## Over-the-air updates (added 2026-10-23)

- The patch runs ArduinoOTA (UDP 3232, host `meshcore-board2`, no mDNS) while
  WiFi is up. **OTA password = the WiFi password.** Flash has two 3.2 MB app
  slots (`default_8MB` layout), so a failed update falls back to the old one.
- Update from this PC: set `MC_WIFI_SSID` / `MC_WIFI_PWD`, then run
  `C:\Code\Radio\tools\ota-board2.ps1` (add `-NoBuild` to push the last build).
  It builds, refuses a build without the SSID, asks the dashboard for a 30 min
  WiFi hold, waits up to 40 min for the board's window, then uploads with
  espota (board connects back to this PC on TCP 3233).
- Once an upload starts, WiFi is held on for 15 min (`PS_OTA_HOLD_MINS`) so a
  failed attempt can retry.
- **WiFi hold:** CLI command `set wifi.hold <mins>` (max 240, 0 releases;
  `get wifi.hold` shows what's left). Only reaches the board while WiFi is up,
  so use the dashboard: `POST http://localhost:8090/api/meshcore/wifi_hold`
  with `{"minutes": 60}` sends it now, or at the next window if the board is
  asleep. The low-battery hibernate still overrides a hold.
- Tested over WiFi on the desk 2026-10-23: upload ~1 min, board rebooted fine.

## Build + flash (PowerShell)

Board on USB first; confirm the port is the ESP32-S3 (see the warning in
meshcore-board2-flash.md: there's an ESP8266 on a CH340 port too).

```
$env:MC_WIFI_SSID='<wifi name>'; $env:MC_WIFI_PWD='<wifi password>'
cd C:\Code\Radio\firmware\MeshCore
pio run -e Heltec_v3_companion_radio_wifi_ps -t upload --upload-port COM9   # was COM7 before 2026-10-23
```

Upload doesn't erase SPIFFS, so identity, contacts and radio settings carry
over (1.18 migrates the 1.16 `/new_prefs` file to `/prefs.json`).

## Dashboard side

`dashboard/app/meshcore_source.py`: a failed TCP connect is reported as
"Board 2 WiFi asleep (power save)" and retried every 15 s instead of being
mistaken for phone contention; a session whose board stops answering two
refreshes in a row is dropped so the next window gets a fresh connection.
`state.py` records `mc_volt` only while connected, so the battery chart
shows real readings instead of a flat line of the last one.
