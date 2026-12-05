# Handoff — e-ink Home Dashboard

Written 2026-12-05 (09:07 UTC) at the end of a Claude Code cloud session, to move the work to
`/Users/msalit/AI_Projects/HomeDashboard` on Marc's Mac.

- **Repo:** `msalit/eink-dashboard` on GitHub, branch `claude/optimistic-lamport-64g748` (no PR, nothing merged to the default branch).
- **Last commit before this file:** `72777f4`.
- **Status in one line:** hub and firmware are written and pass tests and compiles. **Nothing has run against real
  hardware or live accounts yet.**

## Get it onto the Mac

```sh
mkdir -p ~/AI_Projects
git clone -b claude/optimistic-lamport-64g748 https://github.com/msalit/eink-dashboard.git ~/AI_Projects/HomeDashboard
cd ~/AI_Projects/HomeDashboard
```

To let a cloud Claude session read and write this folder directly next time, add it in the Claude desktop app under
Settings → Claude Code → Remote Control. Or run `claude remote-control` in a terminal inside the folder.

## What this is

A home dashboard for an **Xteink X4 Classic** e-reader (ESP32-S3, 800×480 B/W), in two parts:

| Part | Where | What it does |
|---|---|---|
| Hub | `hub/` (Python 3.12, aiohttp, Pillow, Docker) | Polls the data sources and renders each page as a ready-to-display 1-bpp framebuffer (48,000 bytes). Serves it plus button actions over HTTP on the LAN. All layout lives here. |
| Firmware | `firmware/` (PlatformIO, Arduino-ESP32 3.3.7, FreeInk SDK) | Thin client: wakes on a timer (default 5 min), joins Wi-Fi, GETs the page, shows it, deep-sleeps. Power button gives 60 s of interactive use. |

Pages, rendered portrait 480×800 and rotated to the panel's native 800×480:
1. **Climate**: 16 SensorPush sensors in a 4×4 grid. Each has a 240° temperature arc (current), two **24 h range bars**
   (temperature, humidity: dithered low–high band plus a black tick for now), SensorPush alert limits as ticks,
   STALE marker, and inverted range text if the 24 h range crossed an alert limit.
2. **Home**: a curated list of devices (tiles, inverted = on/unlocked/open). Read-only unless `control: true`.
3. **Scenes**: Up/Down to select, Confirm to run.

Preview PNGs (mock data, not real sensors) are in `docs/previews/`.

## Marc's environment (as told to me; not verified)

- **tankNAS** = TrueNAS. It runs Docker, already talks to the SensorPush API, and serves SensorPush status into HomeKit
  through **Homebridge**. The hub is meant to run there as one more compose stack.
- DewberryNAS and eatonNAS are QNAP (QTS); not involved. Firewalla Purple is the router/firewall.
- HomeOps repo (`~/AI_Projects/HomeOps`) holds the infrastructure tooling: `compose/` stacks, `hosts.yaml`,
  `SECRETS.md` (names only), runbooks; control surface is the Cowork VM over SSH. **I only saw its README**, not its files.

## Key decisions and why

- **Server renders, device displays.** HomeKit isn't reachable from the reader at all, and TLS/JSON/layout for 16
  sensors on an MCU is fragile. Changing the look never needs a reflash.
- **Built on the FreeInk SDK** (MIT, `github.com/Free-Ink/freeink-sdk`, pinned to `fe8d01f` in `firmware/fetch_sdk.sh`).
  It's the hardware layer behind CrossPoint Reader. It knows the X4 Classic's pins and buttons, and the panel
  controller differs per unit (SSD1677 / UC8179 / UC8279), which it detects at boot. Not vendored: adding it as a git
  submodule was blocked in the cloud session, so `fetch_sdk.sh` clones it into `firmware/freeink-sdk/` (gitignored).
- **HomeKit has no outside API.** Supported bridges, mixable per device/scene: Homebridge UI API (`homebridge:`),
  Home Assistant (`homeassistant:`), iOS Shortcuts push (`push:` → `POST /api/push`), homebridge-http-webhooks
  (`homebridge_webhook:`), generic `url:`. **Apple Home scenes**: one stateless dummy switch per scene in Homebridge,
  plus an Apple Home automation "when switch turns on → run scene". The reader flips the switch.
- **Sensor source** (`sensorpush.source`): `api` (default, recommended) gives alert limits, reading timestamps (STALE)
  and a true 24 h backfill, at the cost of a second poller and a second copy of the credentials. `homebridge` reuses
  Homebridge but has no timestamps or alert limits; the hub then samples readings itself every 2 min to build history.
- **24 h history**: `hub/app/history.py`, persisted to `history_file` (`/data/history.json`, the compose stack mounts `./data`).

## Layout

```
hub/app/server.py            HTTP API + Hub (snapshot, frames, actions, history loop)
hub/app/render.py            all drawing: header/footer, gauges + 24h bars, tiles, scenes
hub/app/providers/sensorpush.py   SensorPush cloud client (auth, 24h backfill, incremental)
hub/app/providers/homebridge.py   homebridge-config-ui-x API client + service→tile mapping
hub/app/providers/home.py         devices/scenes from all bridges, actions
hub/app/history.py           rolling 24h store
hub/app/config.py            YAML + ${ENV} substitution, defaults
hub/config/*.example         config.yaml + secrets.env templates
hub/tests/test_hub.py        14 tests (fake SensorPush + fake Homebridge servers)
hub/tools/preview.py         render mock previews: python -m tools.preview OUTDIR
firmware/src/main.cpp        whole firmware (wake/fetch/display/buttons/sleep, status screens)
firmware/src/font.h          generated by firmware/tools/gen_font.py (DejaVu Sans Bold 22px)
firmware/platformio.ini      envs: x4c (default, ESP32-S3) and xteink (C3 X4/X3)
.github/workflows/ci.yml     hub tests + firmware build for both envs
```

Device protocol: `GET /api/frame?page=&sel=&bat=&w=&h=` returns raw 1-bpp bytes (MSB first, 1 = white) with headers
`X-Page-Count/Index/Id`, `X-Item-Count`, `X-Refresh-Seconds`, `X-Frame-Hash`. Then `POST /api/action?page=&index=`.
The token goes in `X-Device-Token` (or `?token=`).

## Verified vs. not

Verified in the cloud session:
- `cd hub && pip install -r requirements.txt pytest pytest-aiohttp && pytest`: 14 pass.
- `cd firmware && ./fetch_sdk.sh && cp src/secrets.example.h src/secrets.h && pio run -e x4c -e xteink`: both compile.
  x4c used RAM 15.3% and flash 17.8%, measured before the 24 h-history commit. That commit changed only hub code.

**Not verified. These are the first things to test:**
1. **The firmware has never run on an X4 Classic.** Likely trouble spots:
   - **Orientation**: FreeInk marks the X4C panel orientation as pending. If the picture is wrong, set `portrait_flipped`
     in both `hub/config/config.yaml` and `firmware/src/secrets.h`.
   - Refresh-mode behavior after deep-sleep wake.
   - CW2017 battery % via `BatteryMonitor()`.
   - Button mapping: from the FreeInk profile, which marks it hardware-confirmed. Bottom row Left GPIO5 / Right GPIO2 /
     Confirm GPIO8 / Back GPIO9, side keys GPIO0/GPIO7, Power GPIO3.
2. **SensorPush live API.** Endpoints come from SensorPush's swagger (cross-checked against the `sensorpush-api` and
   `pysensorpush` packages). Unknowns: the `Authorization` header style (the code tries the raw token, then
   `Bearer`); whether `/samples` `limit` counts per sensor or in total (this affects the 24 h backfill, see
   `backfill_limit`); the `startTime` format accepted (the code sends `YYYY-MM-DDTHH:MM:SS.000Z`). If the window
   query fails, the code falls back to current values only and the header says `no 24h history`.
3. **Homebridge UI API** (`/api/auth/login`, `/api/accessories`, `PUT /api/accessories/{uniqueId}`), written from memory
   and tested only against a fake. It needs Homebridge **insecure mode**. Check `GET /api/discover/homebridge` first.
   Unknown whether a non-admin UI user can PUT characteristics.
4. homebridge-http-webhooks URL format and iOS Shortcuts push are best-effort (see README).
5. Battery life: no numbers. Holding the GPIO1 rail through sleep mirrors CrossPoint on this board.

**Back up stock firmware before flashing:** `esptool --chip esp32s3 read-flash 0 0x1000000 x4c-stock-backup.bin`.

## Local dev on the Mac

```sh
# hub
cd hub && python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest pytest-aiohttp && pytest
python -m app.server --mock            # http://localhost:8077/ shows live previews
# fonts: render.py looks for DejaVuSans(-Bold).ttf in hub/app/fonts/, Linux paths, then ~/Library/Fonts
#   and /Library/Fonts. On macOS: brew install --cask font-dejavu. Without it, Pillow's built-in
#   fallback font is used (works, looks worse). The Docker image already has DejaVu.

# firmware
brew install platformio   # or pipx install platformio
cd firmware && ./fetch_sdk.sh && cp src/secrets.example.h src/secrets.h   # then edit secrets.h
pio run -e x4c -t upload && pio device monitor
```

Cloud-sandbox-only workarounds I needed (blocked registry, a locally rebuilt `tool-scons`, certificate overrides)
**shouldn't be needed on the Mac.** Normal `pio run` should fetch everything itself.

## Open questions for Marc

1. What exactly is the existing SensorPush integration on tankNAS: the Homebridge plugin, or a separate container?
   If it's a separate service, the hub could read from it instead of polling SensorPush a second time.
2. Homebridge stack details: network mode (host?), UI port (default 8581), insecure mode on?
3. TrueNAS SCALE version on tankNAS (24.10 or later = Docker apps; older = Kubernetes apps).
4. Is the reader's Wi-Fi segment allowed to reach tankNAS:8077 through Firewalla?
5. "24 h as a bar": implemented as a low–high range bar. Hourly mini-bar-chart is the alternative; history is already stored.

## Suggested next steps

1. Clone (above), run hub tests and `--mock` locally, look at the previews.
2. Read HomeOps' Homebridge compose stack, `hosts.yaml`, `SECRETS.md` and the architecture doc. Then package the hub as
   `HomeOps/compose/eink-hub/` following those conventions (secret names, deploy path through the Cowork VM).
3. Deploy the hub on tankNAS with real credentials. Check `/api/status`, `/api/discover/sensorpush`,
   `/api/discover/homebridge`, then fill in `sensors:` order/labels, `devices:` and `scenes:`.
4. Back up the X4C stock firmware, flash `x4c`, then fix orientation, buttons and refresh behavior on real hardware.
5. Create Homebridge dummy switches and Apple Home automations for the scenes you want.
