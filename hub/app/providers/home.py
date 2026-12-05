"""The "HomeKit" side: curated devices and scenes.

Apple exposes no HomeKit API outside Apple devices, so each configured device or
scene names a *bridge* that can see it:

  homeassistant: <entity_id>      state + control through Home Assistant's REST API
  push: <key>                     state POSTed to the hub (e.g. by an iOS Shortcut)
  homebridge: <name>              state + control through the Homebridge UI API; for
                                  scenes, a dummy switch an Apple Home automation watches
  homebridge_webhook: <id>        scene trigger via a homebridge-http-webhooks switch
                                  that an Apple Home automation maps to the real scene
  url: <http url>                 scene trigger via any webhook

See README "HomeKit: what is and isn't possible".
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import aiohttp

from ..models import Device, ProviderStatus, Scene
from .homebridge import HomebridgeClient, KINDS as HB_KINDS, TOGGLEABLE as HB_TOGGLEABLE, describe_service, \
    find_service, toggle_command

log = logging.getLogger(__name__)

DOMAIN_KIND = {
    "light": "light", "switch": "switch", "fan": "fan", "lock": "lock", "climate": "thermostat",
    "cover": "cover", "binary_sensor": "contact", "sensor": "sensor", "input_boolean": "switch",
    "media_player": "media", "alarm_control_panel": "alarm",
}
TOGGLE_DOMAINS = {"light", "switch", "fan", "input_boolean", "media_player"}
SCENE_SERVICE = {
    "scene": ("scene", "turn_on"), "script": ("script", "turn_on"),
    "automation": ("automation", "trigger"), "button": ("button", "press"),
    "input_button": ("input_button", "press"),
}


def describe_ha_state(st: dict) -> dict[str, Any]:
    """Map a Home Assistant state object to (state text, active flag, detail)."""
    eid = st.get("entity_id", "")
    domain = eid.split(".", 1)[0]
    s = str(st.get("state", "?"))
    a = st.get("attributes") or {}
    unit = a.get("unit_of_measurement", "")
    if s in ("unavailable", "unknown"):
        return {"state": "N/A", "active": None, "detail": "", "available": False}
    if domain in ("light", "switch", "fan", "input_boolean"):
        on = s == "on"
        detail = ""
        if domain == "light" and on and a.get("brightness") is not None:
            detail = f"{round(a['brightness'] / 2.55)}%"
        return {"state": "On" if on else "Off", "active": on, "detail": detail}
    if domain == "lock":
        return {"state": s.capitalize(), "active": s != "locked", "detail": ""}
    if domain == "cover":
        pos = a.get("current_position")
        return {"state": s.capitalize(), "active": s not in ("closed",),
                "detail": f"{pos}%" if pos is not None and s != "closed" else ""}
    if domain == "climate":
        cur, tgt = a.get("current_temperature"), a.get("temperature")
        state = f"{cur:.0f}°" if isinstance(cur, (int, float)) else s.capitalize()
        detail = s.capitalize() + (f" → {tgt:.0f}°" if isinstance(tgt, (int, float)) and s != "off" else "")
        return {"state": state, "active": s not in ("off",), "detail": detail}
    if domain == "binary_sensor":
        dc = a.get("device_class", "")
        on = s == "on"
        words = {"door": ("Open", "Closed"), "window": ("Open", "Closed"), "garage_door": ("Open", "Closed"),
                 "opening": ("Open", "Closed"), "motion": ("Motion", "Clear"), "occupancy": ("Occupied", "Clear"),
                 "moisture": ("WET", "Dry"), "smoke": ("SMOKE", "Clear")}.get(dc, ("On", "Off"))
        return {"state": words[0] if on else words[1], "active": on, "detail": ""}
    if domain == "sensor":
        try:
            v = float(s)
            txt = f"{v:.0f}" if abs(v) >= 10 else f"{v:.1f}"
        except ValueError:
            txt = s
        return {"state": f"{txt}{unit if len(unit) <= 3 else ''}", "active": None, "detail": ""}
    return {"state": s.capitalize()[:10], "active": None, "detail": ""}


class HomeProvider:
    name = "HomeKit"

    def __init__(self, cfg: dict, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session
        self.ha = cfg.get("homeassistant") or {}
        self.hb = cfg.get("homebridge_webhooks") or {}
        self.device_cfg: list[dict] = cfg.get("devices") or []
        self.scene_cfg: list[dict] = cfg.get("scenes") or []
        self.hbc = HomebridgeClient(cfg.get("homebridge") or {}, session)
        self.units = (cfg.get("display") or {}).get("units", "F")
        self.hb_status = ProviderStatus("Homebridge", ok=True, message="")
        self.ha_states: dict[str, dict] = {}
        self.push_values: dict[str, dict] = {}
        self.status = ProviderStatus(self.name, ok=True, message="")

    # ---- Home Assistant ---------------------------------------------------
    def _ha_on(self) -> bool:
        return bool(self.ha.get("url") and self.ha.get("token"))

    async def _ha(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        url = self.ha["url"].rstrip("/") + path
        headers = {"Authorization": f"Bearer {self.ha['token']}"}
        async with self.session.request(method, url, json=body, headers=headers,
                                        ssl=None if self.ha.get("verify_ssl", True) else False,
                                        timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status >= 300:
                raise RuntimeError(f"Home Assistant {path}: HTTP {r.status}")
            return await r.json(content_type=None)

    def _hb_needed(self) -> bool:
        return self.hbc.enabled and (
            any(d.get("homebridge") for d in self.device_cfg + self.scene_cfg)
            or (self.cfg.get("sensorpush") or {}).get("source") == "homebridge")

    async def refresh(self) -> None:
        if self._hb_needed():
            try:
                svcs = await self.hbc.refresh()
                self.hb_status = ProviderStatus("Homebridge", True, f"{len(svcs)} services",
                                                datetime.now(timezone.utc))
            except Exception as e:
                log.warning("Homebridge refresh failed: %s", e)
                self.hb_status = ProviderStatus("Homebridge", False, str(e)[:80], self.hb_status.updated)
        await self._refresh_ha()

    async def _refresh_ha(self) -> None:
        if not self._ha_on():
            return
        wanted = {d["homeassistant"] for d in self.device_cfg + self.scene_cfg if d.get("homeassistant")}
        if not wanted:
            return
        try:
            states = await self._ha("GET", "/api/states")
            self.ha_states = {s["entity_id"]: s for s in states if s.get("entity_id") in wanted}
            self.status = ProviderStatus(self.name, True, f"{len(self.ha_states)} entities",
                                         datetime.now(timezone.utc))
        except Exception as e:
            log.warning("Home Assistant refresh failed: %s", e)
            self.status = ProviderStatus(self.name, False, str(e)[:80], self.status.updated)

    async def run(self) -> None:
        interval = max(10, int(self.ha.get("poll_seconds", 30)) if self._ha_on()
                       else int((self.cfg.get("homebridge") or {}).get("poll_seconds", 30)))
        while True:
            await self.refresh()
            await asyncio.sleep(interval)

    async def discover(self) -> list[dict]:
        if not self._ha_on():
            return []
        states = await self._ha("GET", "/api/states")
        keep = set(DOMAIN_KIND) | set(SCENE_SERVICE)
        return sorted(({"entity_id": s["entity_id"], "name": (s.get("attributes") or {}).get("friendly_name"),
                        "state": s.get("state")} for s in states
                       if s["entity_id"].split(".", 1)[0] in keep), key=lambda d: d["entity_id"])

    # ---- push (iOS Shortcuts etc.) -----------------------------------------
    def push(self, key: str, value: Any) -> None:
        if isinstance(value, dict):
            entry = {"state": str(value.get("state", "?")), "active": value.get("active"),
                     "detail": str(value.get("detail", ""))}
        else:
            entry = {"state": str(value), "active": None, "detail": ""}
        if entry["active"] is None:
            entry["active"] = entry["state"].lower() in ("on", "open", "unlocked", "true", "yes", "1")
        entry["at"] = datetime.now(timezone.utc)
        self.push_values[key] = entry

    # ---- snapshot -----------------------------------------------------------
    def devices(self) -> list[Device]:
        out = []
        for i, d in enumerate(self.device_cfg):
            dev = Device(key=str(i), name=d.get("name", "?"), room=d.get("room", ""), kind=d.get("kind", "other"))
            if eid := d.get("homeassistant"):
                domain = eid.split(".", 1)[0]
                if "kind" not in d:
                    dev.kind = DOMAIN_KIND.get(domain, "other")
                st = self.ha_states.get(eid)
                if st:
                    info = describe_ha_state(st)
                    dev.state, dev.active, dev.detail = info["state"], info["active"], info["detail"]
                    dev.available = info.get("available", True)
                    if not d.get("name"):
                        dev.name = (st.get("attributes") or {}).get("friendly_name", eid)
                else:
                    dev.state, dev.available = "N/A", False
                dev.controllable = bool(d.get("control")) and dev.available and (
                    domain in TOGGLE_DOMAINS or domain in ("lock", "cover"))
            elif hb := d.get("homebridge"):
                s = find_service(self.hbc.services, hb, d.get("service"))
                if s:
                    info = describe_service(s, self.units)
                    dev.state, dev.active, dev.detail = info["state"], info["active"], info["detail"]
                    if "kind" not in d:
                        dev.kind = HB_KINDS.get(s.get("type"), "other")
                    dev.controllable = bool(d.get("control")) and s.get("type") in HB_TOGGLEABLE
                else:
                    dev.state, dev.available = "N/A", False
            elif key := d.get("push"):
                v = self.push_values.get(key)
                if v:
                    dev.state, dev.active, dev.detail = v["state"], v["active"], v["detail"]
                else:
                    dev.state, dev.available = "—", False
            out.append(dev)
        return out

    def scenes(self) -> list[Scene]:
        out = []
        for i, s in enumerate(self.scene_cfg):
            ok = any(s.get(k) for k in ("homeassistant", "homebridge", "homebridge_webhook", "url"))
            if s.get("homebridge") and not find_service(self.hbc.services, s["homebridge"], "Switch"):
                ok = False
            if s.get("homeassistant") and not self._ha_on():
                ok = False
            if s.get("homebridge_webhook") and not self.hb.get("url"):
                ok = False
            out.append(Scene(key=str(i), name=s.get("name", "?"), available=ok))
        return out

    # ---- actions -------------------------------------------------------------
    async def trigger_scene(self, index: int) -> str:
        s = self.scene_cfg[index]
        name = s.get("name", "scene")
        if eid := s.get("homeassistant"):
            domain = eid.split(".", 1)[0]
            svc = SCENE_SERVICE.get(domain)
            if not svc:
                raise ValueError(f"{eid}: not a scene/script/automation/button")
            await self._ha("POST", f"/api/services/{svc[0]}/{svc[1]}", {"entity_id": eid})
        elif hb := s.get("homebridge"):
            svc = find_service(self.hbc.services, hb, "Switch")
            if not svc:
                raise ValueError(f"Homebridge switch '{hb}' not found")
            await self.hbc.set_characteristic(svc["uniqueId"], "On", True)
        elif acc := s.get("homebridge_webhook"):
            url = self.hb["url"].rstrip("/") + "/"
            params = {"accessoryId": acc}
            if not s.get("pushbutton", False):
                params["state"] = "true"
            async with self.session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status >= 300:
                    raise RuntimeError(f"homebridge webhook HTTP {r.status}")
        elif url := s.get("url"):
            method = s.get("method", "POST").upper()
            async with self.session.request(method, url, json=s.get("body"), headers=s.get("headers"),
                                            timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status >= 300:
                    raise RuntimeError(f"webhook HTTP {r.status}")
        else:
            raise ValueError("scene has no trigger configured")
        return f"Ran “{name}”"

    async def toggle_device(self, index: int) -> str:
        d = self.device_cfg[index]
        dev = self.devices()[index]
        if not dev.controllable:
            raise PermissionError(f"{dev.name} is read-only (set control: true)")
        if hb := d.get("homebridge"):
            svc = find_service(self.hbc.services, hb, d.get("service"))
            char, value = toggle_command(svc)
            await self.hbc.set_characteristic(svc["uniqueId"], char, value)
            await asyncio.sleep(1.0)
            await self.refresh()
            return f"Toggled {dev.name}"
        eid = d["homeassistant"]
        domain = eid.split(".", 1)[0]
        if domain == "lock":
            svc = "unlock" if self.ha_states.get(eid, {}).get("state") == "locked" else "lock"
            await self._ha("POST", f"/api/services/lock/{svc}", {"entity_id": eid})
        elif domain == "cover":
            await self._ha("POST", "/api/services/cover/toggle", {"entity_id": eid})
        else:
            await self._ha("POST", "/api/services/homeassistant/toggle", {"entity_id": eid})
        await asyncio.sleep(1.0)  # let HA settle so the redraw shows the new state
        await self.refresh()
        return f"Toggled {dev.name}"
