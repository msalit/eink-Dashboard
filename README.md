# e-ink home dashboard for the Xteink X4

Custom firmware that turns an Xteink X4 (or X3) e-reader into a wall/desk home dashboard,
plus a small hub server that runs on your LAN (e.g. a NAS in Docker).

| Climate (16 SensorPush gauges) | Home (selected HomeKit devices) | Scenes |
|---|---|---|
| ![](docs/previews/portrait_sensors.png) | ![](docs/previews/portrait_home.png) | ![](docs/previews/portrait_scenes.png) |

*Previews are rendered from built-in **mock data**. They are not your sensors.* Landscape versions are in `docs/previews/`.

## How it works

```
 SensorPush cloud ──┐
 Home Assistant ────┤        ┌──────────────┐  1-bit framebuffer (48 KB)  ┌────────────┐
 Homebridge hooks ──┼──────► │  hub (Docker) │ ──────────────────────────► │  Xteink X4 │
 iOS Shortcut push ─┘        │  renders pages│ ◄────────────────────────── │  firmware  │
                             └──────────────┘   button actions (scenes)    └────────────┘
```

- **The hub** (`hub/`, Python + Pillow) polls the data sources and renders each page as a
  ready-to-display 800×480 1-bpp image. All layout lives here, so changing the look doesn't mean reflashing.
- **The firmware** (`firmware/`, ESP32-C3, PlatformIO) is a thin client built on the
  [FreeInk SDK](https://github.com/Free-Ink/freeink-sdk) (MIT), the hardware layer behind CrossPoint Reader.
  It wakes on a timer, joins Wi-Fi, fetches the current page, shows it and goes back to deep sleep.
  Pressing the power button wakes it for 60 s of interactive use.

The reader can't talk to HomeKit itself, and a 400 KB-RAM microcontroller is a bad place to do TLS, JSON and layout
for 16 sensors. That's why the work is done on a server.

### Buttons

| Button | Action |
|---|---|
| Left / Right (front) | previous / next page |
| Up / Down (side) | move the selection (Scenes page, controllable devices) |
| Confirm | run the selected scene / toggle the selected device |
| Back | full (de-ghosting) refresh |
| Power, short press | sleep now (it keeps waking on the timer) |
| Power, hold 2 s | power off (no timed refreshes until you press power again) |

## Gauges (Climate page)

Each sensor gets a 240° arc for temperature, a bar for humidity and the age of its last reading.
- **Scale**: `default_scale` from the config, or per-sensor `temperature: [lo, hi]`.
- **Alert limits**: the temperature/humidity alerts you set in the SensorPush app (when enabled) show as tick marks.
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
2. **Apple Home scenes via Homebridge** (`homebridge_webhook: <id>`) — install the `homebridge-http-webhooks`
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

### 1. Hub (Docker, e.g. QNAP Container Station)

```sh
cd hub
cp config/config.example.yaml config/config.yaml        # edit: sensors, devices, scenes, timezone
cp config/secrets.env.example config/secrets.env         # edit: SensorPush login, tokens
docker compose up -d --build
```

Then open `http://<nas-ip>:8077/?token=<DEVICE_TOKEN>` for live previews of every page, and:
- `/api/status` — what each provider sees and any errors
- `/api/discover/sensorpush` — your sensor names and ids, for the `sensors:` list
- `/api/discover/homeassistant` — entity ids to pick `devices:` / `scenes:` from

To preview without any accounts: `docker run -e EINK_MOCK=1 -p 8077:8077 <image>`, or
`cd hub && pip install -r requirements.txt && python -m app.server --mock`.

The hub serves plain HTTP on your LAN. Don't expose port 8077 to the internet.

### 2. Firmware

> **Back up the stock firmware first.** Flashing overwrites it. With the reader connected over USB-C:
> `esptool --chip esp32c3 read-flash 0 0x1000000 xteink-stock-backup.bin`
> (restore with `esptool --chip esp32c3 write-flash 0 xteink-stock-backup.bin`; older esptool versions call it
> `esptool.py` with `read_flash` / `write_flash`).
> The CrossPoint project's [`docs/fix-bricked-xteink.md`](https://github.com/daveallie/crosspoint-reader/blob/develop/docs/fix-bricked-xteink.md)
> covers recovery if something goes wrong.

```sh
cd firmware
./fetch_sdk.sh                         # clones the FreeInk SDK at a pinned commit
cp src/secrets.example.h src/secrets.h # Wi-Fi, hub URL, token, orientation
pio run -t upload                      # PlatformIO; reader connected by USB-C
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
- On the C3 Xteink boards, GPIO13 gates battery power. Stock/CrossPoint "sleep" actually cuts power, which would
  make timed wake-ups impossible, so this firmware holds GPIO13 high through deep sleep. *Power off* (hold power 2 s) releases it.

## Status — what's tested and what isn't

Tested here:
- Hub unit/integration tests (`cd hub && pytest`): SensorPush parsing and auth flow against a fake API,
  Home Assistant state mapping, frame/action/push endpoints, rotation and bit-packing.
- Rendering at 800×480 (X4) and 792×528 (X3), in portrait and landscape.
- The firmware **compiles** (PlatformIO, FreeInk SDK, X3+X4 C3 target).

**Not tested — I had no hardware or accounts:**
- The firmware has **never run on a real Xteink**. Things most likely to need adjusting: button mapping,
  portrait rotation (if it's upside down, use `portrait_flipped` in both the hub config and `secrets.h`), refresh
  modes after deep-sleep wake, and whether holding GPIO13 keeps your hardware revision powered during sleep.
- Live SensorPush, Home Assistant, Homebridge and Shortcuts integrations (see the caveats above).
- X4 Pro / X4 Classic are ESP32-S3 devices and would need their own build env. They aren't covered here.

## Layout

```
hub/        Python hub (aiohttp + Pillow), Dockerfile, docker-compose, config examples, tests
firmware/   PlatformIO project; src/main.cpp, generated bitmap font, fetch_sdk.sh
docs/       preview images
```

Licenses: the FreeInk SDK is MIT. The firmware's bitmap font is generated from DejaVu Sans (Bitstream Vera license).
