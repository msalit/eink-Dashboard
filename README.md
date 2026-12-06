# e-ink home dashboard for the Xteink X4 Classic

Custom firmware that turns an Xteink **X4 Classic** (ESP32-S3) e-reader into a wall/desk home dashboard,
plus a small hub server that runs on your LAN (e.g. a NAS in Docker). The ESP32-C3 X4 and X3 are also supported
(`pio run -e xteink`).

| Climate (16 SensorPush gauges) | Home (selected HomeKit devices) | Scenes |
|---|---|---|
| ![](docs/previews/portrait_sensors.png) | ![](docs/previews/portrait_home.png) | ![](docs/previews/portrait_scenes.png) |

*Previews are rendered from built-in **mock data**. They are not your sensors.* Landscape versions are in `docs/previews/`.

## How it works

```
 SensorPush cloud ──┐
 Homebridge UI API ─┤        ┌──────────────┐  1-bit framebuffer (48 KB)  ┌──────────────┐
 Home Assistant ────┼──────► │  hub (Docker) │ ──────────────────────────► │ X4 Classic   │
 iOS Shortcut push ─┘        │  renders pages│ ◄────────────────────────── │ firmware     │
                             └──────────────┘   button actions (scenes)    └──────────────┘
```

- **The hub** (`hub/`, Python + Pillow) polls the data sources and renders each page as a
  ready-to-display 800×480 1-bpp image. All layout lives here, so changing the look doesn't mean reflashing.
- **The firmware** (`firmware/`, ESP32-S3/C3, PlatformIO) is a thin client built on the
  [FreeInk SDK](https://github.com/Free-Ink/freeink-sdk) (MIT), the hardware layer behind CrossPoint Reader.
  It wakes on a timer, joins Wi-Fi, fetches the current page, shows it and goes back to deep sleep.
  Pressing the power button wakes it for 60 s of interactive use.

The reader can't talk to HomeKit itself, and a microcontroller is a bad place to do TLS, JSON and layout
for 16 sensors. That's why the work is done on a server.

### Recommended setup when Homebridge already has your SensorPush sensors

If Docker on your NAS already runs Homebridge with a SensorPush plugin, run the hub as one more container
on the same NAS and point it at the Homebridge web UI (`homebridge:` in the config). Then:

- **Devices**: anything in Homebridge can go on the Home page by name (`homebridge: "Porch Light"`).
  HomeKit accessories that aren't in Homebridge (native HomeKit/Matter gear) still can't be read. See below.
- **Scenes**: add one stateless dummy switch per scene in Homebridge (e.g. the `homebridge-dummy` plugin), and in
  the Apple Home app add an automation for each: *when "Scene Good Night" turns on → run scene "Good Night"*.
  The reader turns the switch on through the Homebridge API. You don't need the http-webhooks plugin.
- **Sensors — choose a source** (`sensorpush.source`):
  - `api` (default): the hub logs into the SensorPush cloud itself. You get the **alert limits from the
    SensorPush app** and **reading age/staleness**. The cost is a second poller on your SensorPush account
    (keep `poll_seconds` ≥ 120) and a second copy of the credentials.
  - `connector`: read a service on your LAN that already polls SensorPush, via `connector_url`. The hub
    sends `GET` and expects `[{id, name, type, temperature, humidity, observed}]` (°F, ISO time). It works with
    a small Express "SensorPush → Google Home" style service exposing `/sensors`. Readings keep their timestamps,
    so STALE works, and there's no second SensorPush login or poller. The response has no alert limits, so set
    `temperature_alert:` / `humidity_alert:` per sensor in the config. There's no backfill either: the 24 h bars
    fill as the hub polls (keep `history_file` set).
  - `homebridge`: reuse what Homebridge already has. No second login, but HomeKit doesn't carry timestamps
    or alert limits, so there's no STALE marker and limits come only from the config (`temperature_alert:` per sensor).
    Values also pass through HomeKit's rounding and Homebridge's own poll interval.

  I'd use `api` for the gauges, because staleness is what tells you a sensor or the gateway has died. Use `homebridge`
  if you'd rather not hand the hub your SensorPush login.

The Homebridge accessories API only works with **Homebridge "insecure mode"** (`-I`) turned on. The Accessories tab in
the Homebridge UI needs it too, so you may already have it on. ⚠️ I wrote the Homebridge UI API calls from my knowledge
of homebridge-config-ui-x and tested them only against a fake server. Check `/api/discover/homebridge` first.

### Buttons

| Button | Action |
|---|---|
| Left / Right (bottom row) | previous / next page |
| Up / Down (the two side keys) | move the selection (Scenes page, controllable devices) |
| Confirm | run the selected scene / toggle the selected device |
| Back | full (de-ghosting) refresh |
| Power, short press | sleep now (it keeps waking on the timer) |
| Power, hold 2 s | power off (no timed refreshes until you press power again) |

On the X4 Classic, the bottom row is Left (GPIO5), Right (GPIO2), Confirm (GPIO8) and Back (GPIO9), the side keys are
GPIO0/GPIO7, and Power is GPIO3. That's the FreeInk SDK's mapping, which it marks as hardware-confirmed.

## Gauges (Climate page)

Each sensor gets a 240° arc for the current temperature, two **24-hour range bars** (temperature, then humidity)
and the age of its last reading.
- **24 h bars**: the grey (dithered) band runs from the lowest to the highest reading in the last 24 hours and the
  black tick marks the current value, both on the gauge's scale. The temperature row prints the range (`61–71`).
  If the 24 h range went past an alert limit, that text is **inverted**, so an overnight excursion that has since
  recovered still stands out. The bottom row says how much history the bars cover (`3m · 24h`, or `· 9h` while
  history is still filling).
- **Where the history comes from**: with `source: api` the hub backfills the last 24 h from SensorPush when it
  starts (one request, `backfill_limit` samples per sensor), then fetches only new samples on each poll.
  With `source: homebridge` there are no timestamps, so the hub records a reading every 2 minutes itself and the
  bars fill over the first day. Set `history_file` (mounted at `./data` in docker-compose) so a restart doesn't reset them.
  ⚠️ The backfill uses the API's `startTime` and `limit` fields as documented in SensorPush's swagger spec. I couldn't
  confirm against the live API whether `limit` counts per sensor or in total, or which order samples come back in.
  The code doesn't depend on the order. If the time-window query is rejected, the gauges still show current values
  and the header status says `no 24h history`. If the backfill comes back truncated, it says `24h history partial`.
- **Scale**: `default_scale` from the config, or per-sensor `temperature: [lo, hi]`.
- **Alert limits**: the temperature/humidity alerts you set in the SensorPush app (when enabled) show as tick marks
  on the arc and on the bars.
  A sensor outside its limits gets an inverted name bar and a heavy border. You can override limits per sensor in the config.
- **Stale**: if a reading is older than `stale_minutes`, the arc is drawn hollow and the cell says `STALE · 3h`.
- The grid picks whatever layout gives the largest gauges: 4×4 in portrait, 8×2 in landscape for 16 sensors.

SensorPush data comes from the **SensorPush cloud API**, so you need a SensorPush WiFi Gateway (or G1).
The API was checked against SensorPush's published swagger spec, as packaged in the `sensorpush-api` and `pysensorpush` client libraries.
I could not call the live API from my build environment, so the first real login is untested (see *Status*).

## HomeKit: what is and isn't possible

**Apple doesn't offer a HomeKit API outside Apple devices.** Nothing that isn't an iPhone/iPad/Mac/Apple TV/HomePod can
read HomeKit device states or list your Apple Home scenes. Every "HomeKit dashboard" uses one of these workarounds,
and the hub supports all of them. You can mix them per device or scene:

1. **Home Assistant** (`homeassistant: <entity_id>`) — the best option if you have it, or are willing to run it
   (it runs fine in Docker on a NAS). HA talks to most HomeKit-compatible gear directly (Hue, Ecobee, Lutron,
   Aqara, Matter devices, …), so you get live state, toggling, and HA scenes/scripts.
   Caveat: HA's *HomeKit Device* integration for accessories that **only** speak HomeKit needs the accessory
   removed from Apple Home first. Matter devices can be shared with both.
2. **Homebridge** (`homebridge: <name>`): state and control for anything Homebridge exposes, and Apple Home scenes
   through dummy switches. See *Recommended setup* above.
   Alternative for scenes (`homebridge_webhook: <id>`): install the `homebridge-http-webhooks`
   plugin and create a dummy switch per scene. In the Apple Home app, add an automation: *when "Scene – Movie"
   turns on → run scene "Movie" (then turn the switch off)*. The hub flips the switch with
   `GET http://homebridge:51828/?accessoryId=<id>&state=true`. ⚠️ I wrote this from memory of that plugin's URL
   format and didn't test it against a running Homebridge. Check the plugin's README for your version. If you
   configure the accessory as a *pushbutton*, set `pushbutton: true` on the scene so the hub leaves off `state=true`.
3. **iOS Shortcuts push** (`push: <key>`) — a Shortcut on an iPhone/iPad (or a Mac) that's set up as your home hub
   reads accessory states and POSTs them to the hub:
   `POST http://hub:8077/api/push` with header `Authorization: Bearer <push_token>` and body
   `{"values": {"garage": "Open", "porch": {"state": "On", "active": true}}}`.
   ⚠️ What Shortcuts can do here is the uncertain part: it has Home actions for reading accessory state, but
   how often personal automations can run unattended varies with iOS version. Treat this as best-effort.
4. **Any webhook** (`url:`) for scenes, if you already have something that triggers them.

Devices are **read-only unless you set `control: true`** on them. Locks and covers can be toggled only if you opt in.

## Setup

### 1. Hub (Docker on tankNAS / TrueNAS)

The hub is a plain compose stack, so it fits next to your other stacks (e.g. HomeOps `compose/eink-hub/`).
On TrueNAS SCALE versions that run apps on Docker (24.10 and later), use *Apps → Discover → Custom App →
Install via YAML* with this compose file, or run `docker compose` from a shell on the box. Older SCALE releases
used Kubernetes for apps and work differently; check which version tankNAS is on. Put `config/` and `data/` on a
dataset, not the boot pool.

```sh
cd hub
cp config/config.example.yaml config/config.yaml        # edit: sensors, devices, scenes, timezone
cp config/secrets.env.example config/secrets.env         # edit: SensorPush login, tokens
docker compose up -d --build
```

Then open `http://<nas-ip>:8077/?token=<DEVICE_TOKEN>` for live previews of every page, and:
- `/api/status` — what each provider sees and any errors
- `/api/discover/sensorpush` — your sensor names and ids, for the `sensors:` list
- `/api/discover/homebridge` — Homebridge service names/types, to pick `devices:` / `scenes:` from
- `/api/discover/homeassistant` — entity ids to pick `devices:` / `scenes:` from

To preview without any accounts: `docker run -e EINK_MOCK=1 -p 8077:8077 <image>`, or
`cd hub && pip install -r requirements.txt && python -m app.server --mock`.

The hub serves plain HTTP on your LAN. Don't expose port 8077 to the internet.
If Homebridge runs with host networking (common for the Homebridge image, for mDNS), set `homebridge.url` to
`http://<nas-ip>:8581`. `localhost` won't reach it from inside the hub's container.

**Network (Firewalla):** the reader has to reach `tankNAS:8077` over Wi-Fi. If its SSID is in an IoT group or
network segment that's blocked from LAN servers, add a Firewalla rule allowing only reader → tankNAS TCP 8077.
A DHCP reservation for the reader, and a fixed address for tankNAS in `HUB_URL`, make wake-ups faster and more
reliable.

### 2. Firmware

> **Back up the stock firmware first.** Flashing overwrites it. With the reader connected over USB-C:
> `esptool --chip esp32s3 read-flash 0 0x1000000 x4c-stock-backup.bin`
> (restore with `esptool --chip esp32s3 write-flash 0 x4c-stock-backup.bin`; use `--chip esp32c3` for a C3 X4/X3;
> older esptool versions call it
> `esptool.py` with `read_flash` / `write_flash`).
> The CrossPoint project's [`docs/fix-bricked-xteink.md`](https://github.com/daveallie/crosspoint-reader/blob/develop/docs/fix-bricked-xteink.md)
> covers recovery if something goes wrong.

```sh
cd firmware
./fetch_sdk.sh                         # clones the FreeInk SDK at a pinned commit
cp src/secrets.example.h src/secrets.h # Wi-Fi, hub URL, token, orientation
pio run -e x4c -t upload               # X4 Classic (use -e xteink for a C3 X4/X3)
pio device monitor                     # optional: serial log
```

CI (`.github/workflows/ci.yml`) also builds the firmware and uploads the `.bin` as an artifact.

## Battery and refresh

- Default refresh is every **5 minutes** (`display.refresh_seconds`). Each wake joins Wi-Fi, downloads 48 KB and
  redraws, which typically takes a few seconds awake. The firmware caches the access point/channel, and an optional
  static IP skips DHCP. Both speed up reconnects.
- Every 12th timed refresh is a full refresh, to clear ghosting. The others use the lighter "half" waveform.
- **I don't have battery-life numbers.** It depends on the cell, your Wi-Fi, and the board's sleep current, none of
  which I measured. Expect to keep it on USB power or recharge regularly. Longer intervals help a lot.
- X4 Classic: battery % comes from its CW2017 fuel gauge (via the SDK). GPIO1, the panel/peripheral rail, is held
  on through sleep, the same as CrossPoint does on this board.
- On the C3 Xteink boards, GPIO13 gates battery power. Stock/CrossPoint "sleep" actually cuts power, which would
  make timed wake-ups impossible, so this firmware holds GPIO13 high through deep sleep. *Power off* (hold power 2 s) releases it.

## Status — what's tested and what isn't

Tested here:
- Hub unit/integration tests (`cd hub && pytest`): SensorPush parsing and auth flow against a fake API,
  Home Assistant state mapping, Homebridge (sensors, devices, scene switches) against a fake config-ui-x API,
  frame/action/push endpoints, rotation and bit-packing.
- Rendering at 800×480 (X4 / X4 Classic) and 792×528 (X3), in portrait and landscape.
- The firmware **compiles** for both targets: `x4c` (ESP32-S3) and `xteink` (ESP32-C3 X4/X3).

**Not tested — I had no hardware or accounts:**
- The firmware has **never run on a real Xteink**. Things most likely to need adjusting: button mapping,
  **portrait rotation** (the FreeInk SDK still lists the X4 Classic panel orientation as pending hardware validation.
  If the image is upside down or mirrored, use `portrait_flipped` in both the hub config and `secrets.h`), refresh
  modes after deep-sleep wake, and battery readings from the gauge.
- Live SensorPush, Home Assistant, Homebridge and Shortcuts integrations (see the caveats above).
- X4 Pro (touch, frontlight) isn't a build target. Adding one would be a small change.

## Layout

```
hub/        Python hub (aiohttp + Pillow), Dockerfile, docker-compose, config examples, tests
firmware/   PlatformIO project; src/main.cpp, generated bitmap font, fetch_sdk.sh
docs/       preview images
```

Licenses: the FreeInk SDK is MIT. The firmware's bitmap font is generated from DejaVu Sans (Bitstream Vera license).
