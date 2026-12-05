"""Homebridge source, through the homebridge-config-ui-x REST API (the Homebridge web UI).

  POST /api/auth/login   {username, password}   -> {access_token}
  POST /api/auth/noauth                        -> {access_token}   (UI auth disabled)
  GET  /api/accessories                        -> [service, ...]
  PUT  /api/accessories/{uniqueId} {characteristicType, value}

/api/accessories only works with Homebridge "insecure mode" (-I) enabled, the same
setting the UI's Accessories tab needs. These endpoints are from my knowledge of the
config-ui-x API and have NOT been tested against a live Homebridge.

HomeKit reports temperatures in °C; they are converted to °F internally.
HomeKit carries no reading timestamps, so sensors from here have no "age".
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import aiohttp

from ..models import SensorReading

log = logging.getLogger(__name__)
TOKEN_TTL = 6 * 3600


def c_to_f(c: Optional[float]) -> Optional[float]:
    return None if c is None else c * 9 / 5 + 32


def svc_name(s: dict) -> str:
    return (s.get("serviceName") or (s.get("accessoryInformation") or {}).get("Name") or "").strip()


def acc_name(s: dict) -> str:
    return ((s.get("accessoryInformation") or {}).get("Name") or s.get("serviceName") or "").strip()


def acc_key(s: dict) -> tuple:
    inst = s.get("instance") or {}
    return (inst.get("username") or inst.get("name") or "", s.get("aid"))


def find_service(services: list[dict], name: str, service_type: Optional[str] = None) -> Optional[dict]:
    """Match a configured name against service names first, then accessory names."""
    n = name.strip().lower()
    known = [s for s in services if s.get("type") in KINDS]
    pool = [s for s in (known or services) if not service_type or s.get("type") == service_type]
    for getter in (svc_name, acc_name):
        for s in pool:
            if getter(s).lower() == n:
                return s
    return None


KINDS = {
    "Lightbulb": "light", "Switch": "switch", "Outlet": "outlet", "Fan": "fan", "Fanv2": "fan",
    "LockMechanism": "lock", "GarageDoorOpener": "cover", "WindowCovering": "cover", "Door": "cover",
    "Window": "cover", "Thermostat": "thermostat", "HeaterCooler": "thermostat", "ContactSensor": "contact",
    "MotionSensor": "contact", "LeakSensor": "contact", "OccupancySensor": "contact", "SmokeSensor": "contact",
    "TemperatureSensor": "sensor", "HumiditySensor": "sensor", "AirQualitySensor": "sensor",
}
TOGGLEABLE = {"Lightbulb", "Switch", "Outlet", "Fan", "Fanv2", "LockMechanism", "GarageDoorOpener"}


def describe_service(s: dict, units: str = "F") -> dict[str, Any]:
    t = s.get("type", "")
    v = s.get("values") or {}

    def temp(c):
        if c is None:
            return "?"
        x = c if units.upper() == "C" else c_to_f(c)
        return f"{x:.0f}°"

    if t in ("Lightbulb", "Switch", "Outlet", "Fan", "Fanv2"):
        on = bool(v.get("On", v.get("Active", 0)))
        detail = f"{v['Brightness']}%" if t == "Lightbulb" and on and v.get("Brightness") is not None else ""
        return {"state": "On" if on else "Off", "active": on, "detail": detail}
    if t == "LockMechanism":
        st = v.get("LockCurrentState")
        word = {0: "Unlocked", 1: "Locked", 2: "Jammed"}.get(st, "Unknown")
        return {"state": word, "active": st != 1, "detail": ""}
    if t in ("GarageDoorOpener", "Door", "Window"):
        st = v.get("CurrentDoorState", None if t != "GarageDoorOpener" else 1)
        if t != "GarageDoorOpener":
            pos = v.get("CurrentPosition", 0)
            return {"state": "Closed" if pos == 0 else "Open", "active": pos != 0, "detail": ""}
        word = {0: "Open", 1: "Closed", 2: "Opening", 3: "Closing", 4: "Stopped"}.get(st, "?")
        return {"state": word, "active": st != 1, "detail": ""}
    if t == "WindowCovering":
        pos = v.get("CurrentPosition", 0)
        return {"state": "Closed" if pos == 0 else f"{pos}%", "active": pos != 0, "detail": ""}
    if t in ("Thermostat", "HeaterCooler"):
        mode = {0: "Off", 1: "Heat", 2: "Cool", 3: "Auto"}.get(
            v.get("CurrentHeatingCoolingState", v.get("CurrentHeaterCoolerState")), "")
        tgt = v.get("TargetTemperature")
        detail = mode + (f" → {temp(tgt)}" if tgt is not None and mode not in ("", "Off") else "")
        return {"state": temp(v.get("CurrentTemperature")), "active": mode not in ("", "Off"), "detail": detail}
    if t == "ContactSensor":
        open_ = v.get("ContactSensorState") == 1  # 1 = contact not detected = open
        return {"state": "Open" if open_ else "Closed", "active": open_, "detail": ""}
    if t == "MotionSensor":
        m = bool(v.get("MotionDetected"))
        return {"state": "Motion" if m else "Clear", "active": m, "detail": ""}
    if t == "OccupancySensor":
        m = bool(v.get("OccupancyDetected"))
        return {"state": "Occupied" if m else "Clear", "active": m, "detail": ""}
    if t == "LeakSensor":
        m = bool(v.get("LeakDetected"))
        return {"state": "WET" if m else "Dry", "active": m, "detail": ""}
    if t == "SmokeSensor":
        m = bool(v.get("SmokeDetected"))
        return {"state": "SMOKE" if m else "Clear", "active": m, "detail": ""}
    if t == "TemperatureSensor":
        return {"state": temp(v.get("CurrentTemperature")), "active": None, "detail": ""}
    if t == "HumiditySensor":
        h = v.get("CurrentRelativeHumidity")
        return {"state": "?" if h is None else f"{h:.0f}%", "active": None, "detail": ""}
    return {"state": "?", "active": None, "detail": t}


def toggle_command(s: dict) -> tuple[str, Any]:
    t = s.get("type", "")
    v = s.get("values") or {}
    if t == "LockMechanism":
        return "LockTargetState", 0 if v.get("LockCurrentState") == 1 else 1
    if t == "GarageDoorOpener":
        return "TargetDoorState", 0 if v.get("CurrentDoorState") == 1 else 1
    if t == "Fanv2" and "Active" in v:
        return "Active", 0 if v.get("Active") else 1
    return "On", not bool(v.get("On"))


def sensors_from_accessories(services: list[dict], cfg: dict) -> list[SensorReading]:
    """Build gauges from TemperatureSensor/HumiditySensor services (e.g. a SensorPush plugin).

    Temperature and humidity services on the same accessory are merged into one gauge.
    cfg is the `sensorpush` config section (same `sensors:` list / scales as the API source).
    """
    from .sensorpush import _pair  # shared helper

    filt = (cfg.get("homebridge_filter") or "").lower()  # optional: only accessories whose
    groups: dict[tuple, dict] = {}                         # manufacturer/model contains this
    for s in services:
        if s.get("type") not in ("TemperatureSensor", "HumiditySensor"):
            continue
        info = s.get("accessoryInformation") or {}
        if filt and filt not in f"{info.get('Manufacturer', '')} {info.get('Model', '')}".lower():
            continue
        g = groups.setdefault(acc_key(s), {"name": acc_name(s), "t": None, "h": None, "names": set()})
        g["names"].add(svc_name(s).lower())
        vals = s.get("values") or {}
        if s["type"] == "TemperatureSensor":
            g["t"] = c_to_f(vals.get("CurrentTemperature"))
        else:
            g["h"] = vals.get("CurrentRelativeHumidity")

    default_t = _pair(cfg["default_scale"]["temperature"]) or (40.0, 90.0)
    default_h = _pair(cfg["default_scale"]["humidity"]) or (0.0, 100.0)

    def make(g: dict, o: dict) -> SensorReading:
        r = SensorReading(id=g["name"], name=o.get("label") or g["name"], temperature_f=g["t"], humidity=g["h"],
                          temp_scale=_pair(o.get("temperature")) or default_t,
                          hum_scale=_pair(o.get("humidity")) or default_h, age_known=False)
        r.temp_alert = _pair(o.get("temperature_alert"))
        r.hum_alert = _pair(o.get("humidity_alert"))
        return r

    out, used = [], set()
    for o in cfg.get("sensors") or []:
        key = str(o.get("match", "")).strip().lower()
        hit = next((k for k, g in groups.items() if g["name"].lower() == key or key in g["names"]), None)
        if hit is None:
            out.append(SensorReading(id=key, name=o.get("label") or o.get("match", "?"), age_known=False))
            continue
        used.add(hit)
        out.append(make(groups[hit], o))
    if cfg.get("show_unlisted", True):
        rest = sorted((k for k in groups if k not in used), key=lambda k: groups[k]["name"].lower())
        out.extend(make(groups[k], {}) for k in rest)
    return out


class HomebridgeClient:
    def __init__(self, cfg: dict, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session
        self.token: Optional[str] = None
        self.token_at = 0.0
        self.services: list[dict] = []
        self.fetched_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("url"))

    def _url(self, path: str) -> str:
        return self.cfg["url"].rstrip("/") + path

    async def _login(self) -> None:
        if self.token and time.time() - self.token_at < TOKEN_TTL:
            return
        if self.cfg.get("username"):
            body = {"username": self.cfg["username"], "password": self.cfg.get("password", "")}
            if self.cfg.get("otp"):
                body["otp"] = self.cfg["otp"]
            path = "/api/auth/login"
        else:
            body, path = {}, "/api/auth/noauth"
        async with self.session.post(self._url(path), json=body, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status >= 300:
                raise RuntimeError(f"Homebridge login: HTTP {r.status}")
            self.token = (await r.json(content_type=None))["access_token"]
            self.token_at = time.time()

    async def _req(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        for attempt in range(2):
            await self._login()
            async with self.session.request(method, self._url(path), json=body,
                                            headers={"Authorization": f"Bearer {self.token}"},
                                            timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 401 and not attempt:
                    self.token = None
                    continue
                if r.status >= 300:
                    hint = " (is Homebridge insecure mode on?)" if path.startswith("/api/accessories") else ""
                    raise RuntimeError(f"Homebridge {path}: HTTP {r.status}{hint}")
                return await r.json(content_type=None)

    async def refresh(self) -> list[dict]:
        self.services = await self._req("GET", "/api/accessories") or []
        self.fetched_at = time.time()
        return self.services

    async def set_characteristic(self, unique_id: str, characteristic: str, value: Any) -> None:
        await self._req("PUT", f"/api/accessories/{unique_id}",
                        {"characteristicType": characteristic, "value": value})
