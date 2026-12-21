# Trelva Server

A live web dashboard for the **Simarine Pico** battery monitor. It runs in
Docker on a Raspberry Pi (or any Linux machine) on the same network as the
Pico, and shows everything the Pico's own display does in any browser: phone,
tablet, laptop or a touchscreen kiosk. It can also switch the van's internet
feed (Starlink, Wi-Fi, 4G) on a UMR Ultra router, and read an Enerdrive B-TEC
battery's own BMS over Bluetooth.

![Trelva Server home screen](docs/dashboard-home.png)

<p align="center">
  <img src="docs/dashboard-phone.png" alt="Trelva Server on a phone" width="260">
</p>

![The Pico's 72-hour barograph](docs/dashboard-barograph.png)

## Why

The Simarine mobile app is, frankly, a poor way to keep an eye on your
batteries. In daily use it constantly drops its connection to the Pico, so
half the time you open it you're waiting for it to reconnect instead of
seeing your readings. A dashboard that is simply always there is far more
useful.

Trelva Server does it differently:

- **Always connected.** It listens to the readings the Pico broadcasts on the
  network several times a second, so there's no fragile connection to keep
  alive. It only connects to the Pico for about a second to read the device
  list, and leaves it free for the app otherwise (the Pico serves one app
  connection at a time).
- **Any browser.** Every phone, tablet or screen on the network sees the same
  live dashboard; nothing to install.
- **History and alarms.** 30 days of history for every reading, the Pico's
  own 72-hour barograph, and Pico-style alarms with sound.
- **Runs on a Raspberry Pi.** A Pi draws a few watts, runs Trelva Server in Docker,
  and can drive a small touchscreen as a permanent display.

## Setup

The first time you open Trelva Server, it walks you through setup in the browser:

1. **Find your Pico.** Trelva Server lists any Pico it hears on the network. If it
   doesn't hear one, type the address in and press Test. The screen explains
   where to find it: on the Pico, open **Wi-Fi** in the menu and read
   **TCP IP**. It also covers the Pico's two Wi-Fi modes (joined to your router,
   or running its own hotspot) and what to check when nothing answers.
2. **Check live readings arrive.** It confirms the device list was read and
   live readings are coming in, and says what to fix if they aren't (usually
   Docker networking or a firewall).
3. **Check each screen.** It opens every screen your Pico has sensors for
   (batteries, tanks, temperatures, current sensors, barograph, user sensors)
   with a checklist of what to compare against the Pico's own display. If
   something doesn't match, it tells you whether it's a setting on the Pico
   (names, capacities and tank types live there) or worth reporting.

<p align="center">
  <img src="docs/setup-find.png" alt="Setup: find your Pico" width="48%">
  <img src="docs/setup-check.png" alt="Setup: check each screen against the Pico" width="48%">
</p>

The choice is saved in the data volume. Run setup again at any time from the
**System** screen, for example after moving the Pico to another network.

## Run it on a Raspberry Pi

Any Raspberry Pi that runs 64-bit Raspberry Pi OS works (Pi 3B+, 4, 5 or
Zero 2 W). The image builds for arm64; I haven't run it on an actual Pi yet,
so reports are welcome.

1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In its
   settings, enable SSH and join the **same Wi-Fi network as the Pico**.
   If the Pico runs its own hotspot (AP mode), join that, or better, switch
   the Pico to STA mode so it joins your router (see Setup).
2. Install Docker:

   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker $USER    # then log out and back in
   ```

3. Get Trelva Server and start it:

   ```bash
   git clone https://github.com/synick/Trelva-Server.git trelva-server
   cd trelva-server
   docker compose up -d
   ```

4. Open `http://<pi-address>:8080` (or `http://raspberrypi.local:8080`) from
   any browser on the network. Setup starts automatically.

It starts again by itself after a power cut (`restart: unless-stopped`), and
history, alarm rules and settings live in the `pico-data` Docker volume.
For a permanent display, see [Kiosk display](#kiosk-display).

Tip: give the Pico a fixed address in your router (a DHCP reservation), so
Trelva Server finds it at the same place every time.

To keep it up to date by itself, run `bash deploy/install-auto-update.sh`
once in the `trelva-server` folder (see [Updating](#updating)).

---

## What works, and what doesn't

Tested against one real Pico (firmware as of Dec 2026) with an SCQ25T and an
SC303 module, one lithium battery, one fresh-water tank and one temperature
sensor, with the Pico on a router's network.

**Works**

- Live readings from every sensor the Pico broadcasts: batteries (SoC, V, A,
  Ah, the Pico's own time-to-go), tanks, temperatures, current sensors and
  their Coulomb counters, barometer and its trend, voltage and resistive
  inputs, Pico supply voltage and clock.
- Names, capacities, battery chemistry and tank fluid, as set on the Pico.
  The device list is re-read automatically when the Pico's settings change.
- The Pico's own 72-hour barograph, from the moment the dashboard starts.
- First-run setup in the browser: finding the Pico and checking each screen.
- 30 days of history for every reading, and alarms with sound.
- Any number of browsers at once, alongside the Simarine app.
- Optionally, the battery's own BMS over Bluetooth (Enerdrive B-TEC and
  other Topband batteries): cell voltages, temperature, cycles, capacity and
  protection alarms, beside the Pico's readings. See
  [Battery over Bluetooth](#battery-over-bluetooth).

**Untested** (should work, but no hardware here to prove it)

- Inclinometer (SDI01) screen: decoded from spymarine only.
- More than one battery, fuel / waste / other tank types, more than one
  temperature sensor, other modules than SCQ25T and SC303.
- The Pico in hotspot (AP) mode, other Pico firmware versions.
- An actual Raspberry Pi. The image builds and runs on arm64 (tested on a
  Mac), the same architecture as a Pi 4 or 5 on 64-bit Raspberry Pi OS.

**Not supported**

- **Changing anything on the Pico.** The dashboard is read-only: names,
  capacities, calibration, alarms, Wi-Fi, brightness, lock and counter resets
  are still done on the Pico or in the Simarine app. No write protocol is known.
- **The Pico's own alarm settings.** They can't be read over the network, so
  the dashboard has its own alarm rules (Alarms screen) and the Pico's alarms
  are not mirrored.
- **Simarine cloud / remote mode.** Local network only. To see it away from
  the network, use your own VPN.
- **Several Picos at once.** One dashboard follows one Pico.
- **Logins.** There is no authentication: anyone who can reach the dashboard
  can see it and edit the alarm rules. Keep it on a private network.
- **Still undecoded:** battery slot 3 (not available in any state seen so far) and
  Pico-internal slot 5. They are shown raw on the System screen.

## What's replicated

From the Pico manual (v10) and the device itself (firmware as of Dec 2026).

| Pico screen / feature | Replicated | Notes |
|---|---|---|
| Battery screen: SoC, V, A, remaining Ah, time to full/empty | Yes | Time-to-go is the Pico's own (to its 20 % reserve); Ah ÷ A only as a fallback |
| Tanks screen (water / fuel / waste, level %, litres) | Yes | Colour by fluid type, like the Pico |
| Temperature sensors screen | Yes | |
| Current sensors screen (up to 12 shunts, consumers −, generators +) | Yes | Watts use the battery voltage |
| Barograph with selectable interval | Yes | 3 / 6 / 12 / 24 / 48 / 72 h, read from the Pico's own 72 h history |
| Inclinometer (pitch / roll) | Yes | Screen appears only if an SDI01 is configured; untested: no inclinometer was available |
| User sensors (voltage and resistive inputs) | Yes | Shows "not connected" for open inputs |
| Alarms: low/high limit, delay, Hide / Snooze 5·30 min / Dismiss, sound | Yes | Rules live in Trelva Server: the Pico's alarm settings can't be read over the network |
| History graphs | Yes | Barograph from the Pico; everything else recorded by Trelva Server (SQLite) |
| Pico system info (supply voltage, clock, last settings change) | Yes | System screen, with raw diagnostics |
| Settings menus (add devices, calibration, Wi-Fi, lock, brightness) | No | No known protocol for writing settings; use the Pico or the app |
| Remote mode (via Simarine cloud) | No | Local network only |

## How the Pico talks

The format comes from the [spymarine](https://github.com/christopher-strack/spymarine)
reverse-engineering work (MIT) and was checked against a real Pico: every
frame's CRC verifies and the readings agree with each other.

- **UDP 43210, broadcast**: the Pico pushes a *sensor state* message (type
  `0xB0`, ~10/s) to the whole subnet, with or without a client connected.
- **TCP 5001, request/reply**: *device count* (`0x02`) and *device info*
  (`0x41`) tell you what each device is (battery, tank, shunt …), its name,
  capacity, fluid or chemistry. The Pico serves **one TCP client at a time**,
  so Trelva Server connects for about a second, then disconnects and leaves
  the Simarine app free.
- **Frame**: `00 00 00 00 00 FF | type | 4 bytes | length (BE) | FF | payload | CRC-16`
  (poly 0x1189, init 0, MSB-first, over `frame[1:-3]`).
- **Payload**: records `[id][type]…`. Type 1 = 4-byte value, type 3 = 4-byte
  value at +7, type 4 = string. Each 4-byte value is read as two signed 16-bit
  halves (`first`, `second`) or one 32-bit number.
- **Slots**: each device owns a run of consecutive sensor slots in the
  `0xB0` message, in device-id order (battery 5, shunt 2, barometer 2,
  Pico-internal 6 of which only 0, 4 and 5 are broadcast, most others 1).

| Reading | Where | Scale | Status |
|---|---|---|---|
| Battery SoC | slot 0 `first` | ÷ 160 → % | verified (Ah ÷ capacity agrees) |
| Battery remaining | slot 0 `second` | ÷ 100 → Ah | verified |
| Battery current | slot 1 `second` | ÷ 100 → A | verified |
| Battery voltage | slot 2 `second` | ÷ 1000 → V | verified |
| Battery config | device info prop 14 / prop 16 | TTG SOC MIN ×10 (200 = 20 %) / DISPLAY TYPE (1 simple, 2 detailed) | verified by changing the setting |
| Battery links and ratings | device info props 4, 5, 6 / 7, 8, 10 | VOLTMETER device id; C/20 ×100 Ah; C/10 / C/5 (−1000 = Not Set); TYPE (6 = LiFePO4); TEMPERATURE SENSOR device id | seen: point at the battery's SC303 voltage input and its only temperature sensor, and match its 198 Ah rating |
| Battery time-to-go | slot 4 signed 32-bit | seconds, − = discharging; `7FFFFFFF` = none | verified: runs to the TTG SOC MIN reserve (20 %), on ~20–30 s averaged current; positive = time to full while charging (seen at +8.5 A) |
| Tank level / volume | slot 0 `first` / `second` | ÷ 10 → % / L | verified (L ÷ capacity agrees) |
| Temperature | slot 0 `second` | ÷ 10 → °C | verified |
| Shunt current | slot 0 `second` | ÷ 100 → A | verified |
| Shunt Coulomb counter | slot 1 signed 32-bit | mAh ÷ 1000 → Ah, same sign as the current | verified: tracks ∫I dt (1 count = 3.6 A·s); the Pico's per-sensor net total since reset (manual 7.9.2) |
| Barometer | slot 0 32-bit | ÷ 100 → mbar | verified: the Pico's barograph screen showed the same 995.4 mbar it broadcast |
| Barometer trend | slot 1 signed 32-bit | Pa/h ÷ 100 → mbar/h | verified: the least-squares slope of the Pico's last-hour barograph (scale 1.008, within 2.4 Pa/h); the trend on the Pico's barograph screen (manual 8.3.1), which showed 0.8 mbar/h with one arrow while broadcasting 0.75 |
| Voltage input | slot 0 `second` | ÷ 1000 → V | verified (SC303 = battery V) |
| Resistive input | slot 0 `second` | Ω, −1 = open | verified |
| Inclinometer | slot 0 `second` | ÷ 10 → ° | from spymarine, untested |
| Pico supply | internal slot 0 `second` | ÷ 1000 → V | verified |
| Pico clock | system slot 0 32-bit | Unix seconds (UTC) | verified |
| Pico local clock | device type 7, slot 0 32-bit | Unix seconds + the Pico's time-zone offset | seen live (UTC + 11 h) |
| Pico settings last changed | internal slot 4 32-bit | Unix seconds (Pico clock) | verified: moved from 2026-06-09 to the minute a battery setting was changed on the Pico, constant otherwise; triggers a device re-read |

**Barograph history (`0xC1`, ~1/s, decoded):** the Pico broadcasts its own
72-hour barograph. Payload: `00 0B | timestamp | FF | timestamp | FF | n | FF`
then `n` records of `[uint16][uint16][FF]`, 450 samples, newest first. The
timestamp is the newest sample's time on the Pico's clock. Samples 0–35 are
5-minute samples (3 h); 36–449 are 10-minute samples (69 h), each the floor of
the mean of two 5-minute samples, recomputed every broadcast. `value + 80000`
= pascals. Checked against live barometer readings and across snapshots 5, 15
and 20 minutes apart. A Pico's clock can drift (the test unit ran about a minute fast), so
sample times are corrected using the clock it broadcasts.

**Still unknown** (shown raw on the System screen so they can be decoded):
battery slot 3 (always `7FFFFFFF` = not available: while charging and
discharging, with DISPLAY TYPE Simple or Detailed, and with a temperature
sensor assigned, so it isn't battery temperature; C/10 and C/5 are the only
battery settings left unset here),
and Pico-internal slot 5 (always −1002, the same value as device 2, a type-4
"Sensor 1"). Pico-internal slots 1–3 are never broadcast. The firmware image
would answer these quickly.

The system device (type 10) holds the Pico's Wi-Fi name and password; it is
never exposed by the API.

---

## Screens

Home · Batteries · Tanks · Temperatures · Current sensors · Barograph ·
Inclinometer · User sensors · Alarms · System. Tap the tabs or swipe left and
right (the Pico's up/down buttons). Screens can be linked directly, e.g.
`/#baro`, and the barograph range too: `/?baro=72#baro`.

## Run it

### Docker on any Linux machine

```bash
cp .env.example .env        # optional: setup in the browser covers PICO_IP
docker compose up -d
```

Open `http://<host>:8080` and follow the setup. History, alarm rules and
settings are kept in the `pico-data` volume.

`network_mode: host` is required. The Pico broadcasts its readings, and
broadcasts don't cross Docker's bridge network. Docker Desktop on Mac or
Windows can't see the real LAN even with host networking, so there use
replay mode, run it natively, or on Windows 11 use WSL2 as below.

### Docker on Windows 11 (WSL2)

Docker Engine inside Ubuntu on WSL2, with WSL's *mirrored* networking so
the container shares the PC's network address and hears the Pico. No Docker
Desktop. Needs Windows 11 22H2 or later.

1. In an **administrator** PowerShell, in a copy of this repo:

   ```powershell
   Set-ExecutionPolicy -Scope Process Bypass
   .\deploy\windows\setup-windows.ps1
   ```

   It installs WSL and Ubuntu, turns on mirrored networking, opens UDP 43210
   and TCP 8080 to the local network only (in Windows Firewall and the
   Hyper-V firewall that guards WSL), and adds a task that starts Ubuntu at
   boot and keeps it running. If it installed WSL, reboot and run it again.
2. Open **Ubuntu** from the Start menu, create its user, then:

   ```bash
   git clone https://github.com/synick/Trelva-Server.git ~/trelva-server
   bash ~/trelva-server/deploy/windows/setup-wsl.sh
   ```

   The first run turns on systemd and asks you to run `wsl --shutdown` in
   PowerShell; run it again to install Docker, check the Pico's broadcasts
   reach WSL, and start the dashboard.
3. Open `http://<PC's address>:8080`. Reboot once, without logging in, to
   check it comes back by itself.

### Updating

The image is built from this repository on every change and published as
`ghcr.io/synick/trelva-server`. In the folder with `docker-compose.yml`:

```bash
bash deploy/update.sh                # pull the latest image, restart if it changed
bash deploy/install-auto-update.sh   # or: check every 10 minutes
```

Your `.env`, history, alarm rules and settings are kept. `update.sh` waits for
the new version to answer before it says it's done. The System screen shows
the version that's running. The automatic check's log:
`journalctl -u pico-dash-update`.

To build the image yourself instead: `docker build -t ghcr.io/synick/trelva-server:latest .`

### Battery over Bluetooth

Some lithium batteries report on themselves over Bluetooth: Enerdrive B-TEC
and others with a **Topband BMS** (they advertise service `FFE0`). Trelva Server
can show those readings next to the Pico's: each cell's voltage and the
imbalance between them, battery temperature, charge cycles, full capacity
(and health, if you set `BMS_RATED_AH`), and the battery's protection alarms
(too hot or cold to charge, overcurrent, over/undervoltage). They are kept in
history and can have alarms like any other reading.

The dashboard doesn't use Bluetooth itself (Docker on Windows can't reach
it), so a small **bridge** on the same machine reads the battery and passes
the readings on. On Windows, in a copy of this repo:

1. Close the battery's phone app (the battery takes one connection at a
   time), then find its address:

   ```powershell
   Set-ExecutionPolicy -Scope Process Bypass
   .\deploy\windows\bms-bridge\install-bms-bridge.ps1 -Scan
   ```

2. In an **administrator** PowerShell, install the bridge with that address:

   ```powershell
   .\deploy\windows\bms-bridge\install-bms-bridge.ps1 -Address 11:22:33:44:55:66 -Name "House battery"
   ```

It runs from boot, reads the battery every 30 s (connect, listen a few
seconds, disconnect, so the phone app can still get in), and logs to
`%LOCALAPPDATA%\Trelva Server\bms-bridge.log`. The readings appear on the
Batteries screen, and the System screen shows whether the bridge is getting
through. Remove it with `-Remove`.

The battery's address stays on that machine (it's only passed to the
scheduled task). The dashboard accepts readings only from the machine it
runs on (`BMS_PUSH_FROM`). Decoding follows the Topband driver in
[aiobmsble](https://github.com/patman15/aiobmsble) (Apache-2.0), checked
against an Enerdrive B-TEC battery; other Topband batteries should work but
are untested.

### Natively (development)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
python main.py              # http://localhost:8080
```

Without a Pico, replay the saved capture:

```bash
PICO_REPLAY_FILE=tests/fixtures/pico_capture.json DATA_DIR=data-replay python main.py
```

### Find the Pico and see what it has

```bash
python tools/discover_pico.py            # waits for the Pico's broadcast
python tools/discover_pico.py --raw      # include undecoded slots
```

### Tests

```bash
python -m pytest -q
```

The tests decode `tests/fixtures/pico_capture.json`, a real Pico capture with
the Wi-Fi name and password, the Pico's serial number, the sensors' serial
numbers and the Pico's network addresses removed (CRCs recomputed).

**Don't commit a fresh capture without scrubbing it the same way.** A raw
capture contains your Pico's Wi-Fi password in plain text, and the default
password is derived from the serial number. Fresh captures belong in
`captures/` (or any `*.capture.json` / `*.pcap` file), which `.gitignore`
keeps out of the repository.

## Configuration (`.env`)

| Variable | Default | |
|---|---|---|
| `PICO_IP` | empty | Pico address; empty = first Pico heard. An address chosen in setup takes precedence |
| `PICO_UDP_PORT` / `PICO_TCP_PORT` | 43210 / 5001 | |
| `PICO_REPLAY_FILE` | | Replay a capture instead of the network |
| `DATA_DIR` | `./data` (`/data` in Docker) | `history.db`, `alarms.json`, `settings.json` |
| `HISTORY_INTERVAL_S` / `HISTORY_DAYS` | 60 / 30 | Averaged sample interval, retention |
| `WS_PUSH_INTERVAL` | 1.0 | Seconds between screen updates |
| `PORT` | 8080 | |
| `UMR_IP`, `UMR_PASSWORD` | | Internet feed switching on the UMR (see below); mock without a password |
| `MDNS_ADVERTISE` | true | Announce `_trelva._tcp` ("Trelva on <host>") over Bonjour so apps on the network find the server |
| `BMS_RATED_AH` | empty | The Bluetooth battery's rated capacity, to show its health (full capacity ÷ rating) |
| `BMS_PUSH_FROM` | `127.0.0.1,::1` | Addresses allowed to send battery readings (the Bluetooth bridge) |
| `PICO_DROPOUT_S` | 5 | Seconds without broadcasts that count as a Pico dropout (see below) |
| `PICO_FRIDGE_KEY` | auto | The fridge's shunt metric; auto = the first current sensor named "Fridge" |
| `FRIDGE_STEP_A` | 1.5 | A jump this big within 5 s counts as a compressor start |
| `DIAG_WAN_POLL_S` | 30 | How often the dropout log asks the UMR which feed is in use (0 = never) |
| `CLOUD_URL` | empty | Optional remote access: the cloud service's address. Stays off until paired with a claim code from an account that has remote access |

Default alarms (Pico unreachable, battery SoC < 20 %, battery < 12.0 V,
fresh water < 15 %, waste > 85 %) are written to `alarms.json` the first time
the device list is read. Change them on the Alarms screen.

## Pico Wi-Fi dropout log

Every time the Pico's broadcasts stop for `PICO_DROPOUT_S` seconds, the
dashboard writes the gap to `dropouts.jsonl` in the data folder (`/data` in
Docker), with what was going on around it:

- **Fridge:** the fridge shunt's current over the minute before, and how long
  before the gap the compressor started (a jump of `FRIDGE_STEP_A`); the
  Pico's own supply voltage (a dip); the battery's BMS voltage and current
  during the gap (Bluetooth keeps reporting while the Pico is gone).
- **Regular intervals:** wall-clock start times and the time since the last
  gap. Container restarts are logged too, so a gap is never measured across one.
- **UMR feed:** which feed was in use when the gap began and ended, and every
  feed change (`wan_change`, logged whether or not the Pico is out), plus
  whether the router answered at all.

Each time the Pico's device list is read, a `pico_info` line records the
device count, the module models and the PICO INTERNAL device's properties,
without its serial, IDs, Wi-Fi name or addresses.

```bash
docker exec Trelva Server python tools/dropout_report.py /data/dropouts.jsonl
curl http://<host>:8080/api/diagnostics/dropouts     # the same events as JSON
```

The report lists every gap, then counts how many lined up with a compressor
start (within 30 s) or a supply dip, whether the gaps fall on whole multiples
of a fixed period (15 min to 24 h, for a DHCP lease renewal), and how many had
a feed change within two minutes.

## Internet feed switching (UMR Ultra)

The Home screen has an **Internet feed** tile: Starlink · Wi-Fi · 4G. Tapping
one makes it the UMR's primary internet connection. The other two stay on as
failover in the order they had, the same as dragging a connection to the top
of **Internet → Internet Priority** in the UMR's own web portal. A feed that
is off on the router (grey dot in the portal, e.g. Wi-Fi with no network set
up) is greyed out and can't be picked: set it up and turn it on in the portal
first, so a switch can never leave the van on a feed that isn't there.

Each button shows the feed's live state, as on the portal's Internet page:
**In use** (carrying the traffic), **Standby** (connected, ready for failover),
**Connecting…**, **No connection** / **Not connected** (e.g. no saved Wi-Fi in
range), or for 4G **No SIM** / **SIM PIN needed**.

**Switching restarts the router's network.** The UMR applies a new order by
restarting its networking, so everything on its Wi-Fi (phones, and this screen
if it's on that Wi-Fi) drops off for up to a minute. The UMR portal does the
same. So every switch takes two taps: the first says what will happen (and, for
a feed with no connection, that the router would stay on the feed in use), a
second tap within 8 s switches.

While the Wi-Fi is down nothing from the server can reach the screen, so the
countdown ("Back in about 42 s") runs in the page itself, every request has a
short timeout, and the page tries the server every 3 s. Meanwhile the server
watches the router on its own (every 2 s) to see it drop out and come back.
When the screen is back online it shows "Switched to 4G", "The switch didn't
take" if the router still has the old feed first, or an error if the router
hasn't come back after 3 minutes. Further switches are refused (409) until the
router is back. If the first feed
in line isn't connected, the status line says which feed the router is really
using. The tile re-reads the router every 15 s, so changes made in the portal or
the UniFi app show up too.

Set in `.env`:

| Variable | Default | |
|---|---|---|
| `UMR_IP` | `192.168.1.1` | The router (the van's gateway) |
| `UMR_PASSWORD` | | The password you type on the UMR Local Portal (`https://<UMR_IP>`). There is no username to set |
| `UMR_MOCK_MODE` | `auto` | `auto` = mock until a password is set; `true` forces mock |
| `UMR_LABEL_WAN` | `Starlink` | Name shown for the router's Ethernet WAN port |
| `UMR_VERIFY_TLS` | `false` | The UMR's certificate is self-signed |

How it talks to the router (from the portal's own web app): HTTPS JSON-RPC
over ubus. `POST /ubus/call/session` `login` returns a session (the portal always sends the fixed username `ui` with the password, and so does campvan-dash);
`POST /ubus/call/uimqtt` with `Authorization: Bearer <session>` calls
`GetDeviceStatus` (live state: `inet_source.lan` / `.wifi` / `.lte` = `active`,
`connected`, `disconnected`, `searching` …), `ShadowReadLocal {"shadow": "networks"}` (reply wrapped in `data`)
and `ShadowWriteLocal` with section
`network_source`: an ordered list of `{"source": "WAN" | "WIFIWAN" | "LTE",
"enable": bool}`, first = primary. Nothing else on the router is changed.
Starlink is assumed to be plugged into the Ethernet WAN port; Wi-Fi is the
UMR's Wi-Fi WAN (e.g. a campsite hotspot), 4G its built-in modem. The UMR has
no SSH, so the old SSH/EdgeOS settings (`UMR_USER`, `UMR_SSH_KEY`,
`WAN_IFACE_*`, `UMR_LB_GROUP`) are gone.

API: `GET /api/network/status`, `POST /api/network/primary {"feed": "starlink"}`,
`POST /api/network/priority {"priority": ["lte", "starlink", "wifi"]}`.

## Kiosk display

Point Chromium at the dashboard in kiosk mode, for example:

```
chromium-browser --kiosk --noerrdialogs --disable-infobars \
  --autoplay-policy=no-user-gesture-required http://localhost:8080
```

`--autoplay-policy` lets alarm beeps play without a first tap on the screen.


## Layout

```
main.py                     FastAPI app: routes, WebSocket, 1 s tick loop
backend/simarine/protocol.py  framing, CRC, property records, requests
backend/simarine/devices.py   device model, slot layout, reading decode
backend/simarine/client.py    UDP listener, TCP discovery, replay, snapshot
backend/simarine/barograph.py the Pico's 72 h barograph history (0xC1)
backend/metrics.py          flattened readings for history and alarms
backend/history.py          SQLite history with bucketed queries
backend/alarms.py           Pico-style alarm rules and state
backend/settings.py         first-run setup: chosen Pico, screen checks
backend/discovery.py        Bonjour announcement, so apps find the server
commands/network.py         UMR internet feed switching (ubus JSON-RPC, mock)
frontend/templates/dashboard.html  the whole UI, no build step, no CDN
tools/discover_pico.py      command-line discovery and decode
deploy/update.sh            pull the latest image and restart if it changed
deploy/install-auto-update.sh  update timer, every 10 minutes (systemd)
deploy/windows/             Windows 11 setup: WSL2 + Docker Engine
deploy/windows/bms-bridge/  Windows Bluetooth bridge for the battery's own BMS
backend/bms.py              battery BMS frames (Topband / Enerdrive B-TEC)
tests/                      protocol, devices, alarms, history, setup, API, router
docs/                       screenshots
```
