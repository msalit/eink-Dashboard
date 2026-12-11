"""SensorPush cloud API client.

Endpoints (POST, JSON) under https://api.sensorpush.com/api/v1, as documented in
SensorPush's published swagger spec and used by the `sensorpush-api` and
`pysensorpush` client libraries:

  /oauth/authorize     {email, password}      -> {authorization}
  /oauth/accesstoken   {authorization}        -> {accesstoken}   (valid ~1 h)
  /devices/sensors     {}                     -> {<id>: {name, alerts, battery_voltage, ...}}
  /samples             {limit: 1}             -> {sensors: {<id>: [{observed, temperature, humidity}]}}

Requires a SensorPush WiFi/G1 gateway: sensors only reach the cloud through one.
Temperatures from the API are °F. SensorPush asks clients not to poll more than
once a minute, so poll_seconds is clamped to >= 60.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiohttp

from ..models import ProviderStatus, SensorReading

log = logging.getLogger(__name__)
API = "https://api.sensorpush.com/api/v1"
TOKEN_TTL = 50 * 60
SENSOR_META_TTL = 30 * 60


def parse_time(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_time(dt: datetime) -> str:
    """UTC timestamp in the style the API returns ("2026-12-05T10:00:00.000Z")."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _pair(v) -> Optional[tuple[float, float]]:
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return float(v[0]), float(v[1])
    return None


def build_readings(cfg: dict, sensors_meta: dict, samples: dict) -> list[SensorReading]:
    """Merge /devices/sensors and /samples responses into ordered readings.

    Pure function so it can be unit-tested without the network.
    """
    default_t = _pair(cfg["default_scale"]["temperature"]) or (40.0, 90.0)
    default_h = _pair(cfg["default_scale"]["humidity"]) or (0.0, 100.0)
    use_alerts = cfg.get("use_alert_thresholds", True)
    dflt = cfg.get("default_alerts") or {}
    dflt_t, dflt_h = _pair(dflt.get("temperature")), _pair(dflt.get("humidity"))
    exempt = {str(x).strip().lower() for x in cfg.get("alerts_exempt") or []}
    listed = cfg.get("sensors") or []

    groups = [g for g in (cfg.get("groups") or []) if isinstance(g, dict)]
    group_of: dict[str, tuple[int, int]] = {}  # lower-case name or id -> (group index, position in group)
    for gi, g in enumerate(groups):
        for pos, key in enumerate(g.get("sensors") or []):
            group_of.setdefault(str(key).strip().lower(), (gi, pos))

    def find_group(sid: str, meta_name: str):
        return group_of.get(sid.lower()) or group_of.get((meta_name or "").strip().lower())

    by_name: dict[str, tuple[str, dict]] = {}
    for sid, meta in (sensors_meta or {}).items():
        if meta.get("active") is False:
            continue
        by_name[(meta.get("name") or sid).strip().lower()] = (sid, meta)

    sample_map = (samples or {}).get("sensors") or {}

    def make(sid: str, meta: dict, override: dict) -> SensorReading:
        pts = sample_map.get(sid) or [{}]
        # newest sample, whatever order the API returns them in
        s = max(pts, key=lambda p: parse_time(p.get("observed")) or datetime.min.replace(tzinfo=timezone.utc))
        gp = find_group(sid, meta.get("name") or "")
        g = groups[gp[0]] if gp else {}
        r = SensorReading(
            id=sid,
            name=override.get("label") or meta.get("name") or sid,
            temperature_f=s.get("temperature"),
            humidity=s.get("humidity"),
            observed=parse_time(s.get("observed")),
            battery_v=meta.get("battery_voltage"),
            temp_scale=_pair(override.get("temperature")) or _pair(g.get("temperature")) or default_t,
            hum_scale=_pair(override.get("humidity")) or _pair(g.get("humidity")) or default_h,
            group=str(g.get("name") or ""),
            style="humidity" if g.get("style") == "humidity" else "temperature",
        )
        r.temp_alert, r.hum_alert = dflt_t, dflt_h  # lowest precedence: config-wide default limits
        alerts = meta.get("alerts") or {}
        if use_alerts:
            t = alerts.get("temperature") or {}
            if t.get("enabled"):
                r.temp_alert = (t.get("min"), t.get("max"))
            h = alerts.get("humidity") or {}
            if h.get("enabled"):
                r.hum_alert = (h.get("min"), h.get("max"))
        # Explicit thresholds in config win over the app's alert settings.
        if _pair(override.get("temperature_alert")):
            r.temp_alert = _pair(override["temperature_alert"])
        if _pair(override.get("humidity_alert")):
            r.hum_alert = _pair(override["humidity_alert"])
        if {sid.lower(), (meta.get("name") or "").strip().lower()} & exempt:  # e.g. an outdoor sensor
            r.temp_alert = r.hum_alert = None
        return r

    out: list[SensorReading] = []
    used: set[str] = set()
    for entry in listed:
        key = str(entry.get("match", "")).strip().lower()
        hit = by_name.get(key)
        if not hit:  # allow matching by sensor id too
            hit = next(((sid, m) for sid, m in (sensors_meta or {}).items() if sid.lower() == key), None)
        if not hit:
            out.append(SensorReading(id=key, name=entry.get("label") or entry.get("match", "?")))
            continue
        used.add(hit[0])
        out.append(make(hit[0], hit[1], entry))
    if cfg.get("show_unlisted", True):
        rest = sorted(((sid, m) for _, (sid, m) in by_name.items() if sid not in used),
                      key=lambda p: (p[1].get("name") or p[0]).lower())
        out.extend(make(sid, m, {}) for sid, m in rest)
    if groups:  # sections in config order, sensors in the order each group lists them; the rest after
        def gkey(ir):
            i, r = ir
            gp = find_group(r.id, next((m.get("name") for k, m in (sensors_meta or {}).items() if k == r.id), r.name))
            return (gp if gp else (len(groups), i))
        out = [r for _, r in sorted(enumerate(out), key=gkey)]
    return out


class SensorPushProvider:
    name = "SensorPush"

    def __init__(self, cfg: dict, session: aiohttp.ClientSession, history=None):
        self.cfg = cfg
        self.session = session
        self.history = history  # HistoryStore or None
        self.latest: dict[str, dict] = {}  # sensor id -> newest sample seen
        self.backfilled = False
        self.history_note = ""
        self.token: Optional[str] = None
        self.token_at = 0.0
        self.auth_style = "raw"  # raw token in Authorization; falls back to "Bearer <t>"
        self.meta: dict = {}
        self.meta_at = 0.0
        self.readings: list[SensorReading] = []
        self.status = ProviderStatus(self.name, ok=False, message="starting")

    async def _post(self, path: str, body: dict, auth: bool = True) -> dict:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if auth:
            await self._ensure_token()
            headers["Authorization"] = self.token if self.auth_style == "raw" else f"Bearer {self.token}"
        async with self.session.post(API + path, json=body, headers=headers,
                                     timeout=aiohttp.ClientTimeout(total=30)) as r:
            if auth and r.status in (401, 403):
                if self.auth_style == "raw":
                    self.auth_style = "bearer"
                else:
                    self.auth_style = "raw"
                    self.token = None  # force a fresh login next time
                raise PermissionError(f"{path}: HTTP {r.status}")
            if r.status != 200:
                raise RuntimeError(f"{path}: HTTP {r.status} {await r.text()}"[:200])
            return await r.json(content_type=None)

    async def _ensure_token(self) -> None:
        if self.token and time.time() - self.token_at < TOKEN_TTL:
            return
        if not self.cfg.get("email") or not self.cfg.get("password"):
            raise RuntimeError("sensorpush.email / sensorpush.password not set")
        a = await self._post("/oauth/authorize",
                             {"email": self.cfg["email"], "password": self.cfg["password"]}, auth=False)
        t = await self._post("/oauth/accesstoken", {"authorization": a["authorization"]}, auth=False)
        self.token, self.token_at = t["accesstoken"], time.time()

    async def refresh(self) -> None:
        try:
            for attempt in range(2):
                try:
                    if not self.meta or time.time() - self.meta_at > SENSOR_META_TTL:
                        self.meta = await self._post("/devices/sensors", {})
                        self.meta_at = time.time()
                    samples = await self._fetch_samples()
                    break
                except PermissionError:
                    if attempt:
                        raise
            self._ingest(samples)
            self.readings = build_readings(self.cfg, self.meta,
                                           {"sensors": {k: [v] for k, v in self.latest.items()}})
            self.status = ProviderStatus(self.name, True, f"{len(self.readings)} sensors{self.history_note}",
                                         datetime.now(timezone.utc))
        except Exception as e:  # keep last good data, surface the error on screen
            log.warning("SensorPush refresh failed: %s", e)
            self.status = ProviderStatus(self.name, False, str(e)[:80], self.status.updated)

    async def _fetch_samples(self) -> dict:
        """24 h backfill on the first poll, then only samples since the newest one seen.

        Falls back to {limit: 1} (current values only) if the time-window query is
        rejected, so the gauges keep working even if the range bars can't.
        """
        if self.history is None:
            return await self._post("/samples", {"limit": 1})
        now = datetime.now(timezone.utc)
        if not self.backfilled:
            body = {"startTime": fmt_time(now - timedelta(hours=24)),
                    "limit": int(self.cfg.get("backfill_limit", 1500))}
        else:
            newest = max((parse_time(v.get("observed")) for v in self.latest.values()), default=None)
            start = (newest or now - timedelta(hours=1)) - timedelta(minutes=5)
            body = {"startTime": fmt_time(start), "limit": 60}
        try:
            data = await self._post("/samples", body)
        except PermissionError:
            raise
        except Exception as e:
            log.warning("SensorPush history query failed (%s); falling back to latest only", e)
            self.history_note = " · no 24h history"
            return await self._post("/samples", {"limit": 1})
        if not self.backfilled:
            self.backfilled = True
            self.history_note = " · 24h history partial" if data.get("truncated") else ""
            log.info("SensorPush backfill: %s samples, truncated=%s", data.get("total_samples"), data.get("truncated"))
        return data

    def _ingest(self, samples: dict) -> None:
        for sid, pts in ((samples or {}).get("sensors") or {}).items():
            for p in pts or []:
                obs = parse_time(p.get("observed"))
                if obs is None:
                    continue
                cur = parse_time((self.latest.get(sid) or {}).get("observed"))
                if cur is None or obs > cur:
                    self.latest[sid] = p
                if self.history is not None:
                    self.history.add(sid, obs.timestamp(), p.get("temperature"), p.get("humidity"))

    async def run(self) -> None:
        interval = max(60, int(self.cfg.get("poll_seconds", 120)))
        while True:
            await self.refresh()
            await asyncio.sleep(interval)

    async def discover(self) -> list[dict]:
        meta = await self._post("/devices/sensors", {})
        return [{"id": k, "name": v.get("name"), "active": v.get("active"),
                 "alerts": v.get("alerts")} for k, v in meta.items()]
