"""HTTP hub: aggregates providers, renders frames for the e-reader, runs actions.

Device-facing endpoints (token via ?token= or X-Device-Token when configured):
  GET  /api/frame?page=N&sel=I&bat=P&w=800&h=480   -> raw 1-bpp framebuffer
       headers: X-Page-Count, X-Page-Index, X-Page-Id, X-Item-Count, X-Refresh-Seconds, X-Frame-Hash
  POST /api/action?page=N&index=I                 -> {"ok": bool, "message": str}

Everything else (previews, discovery, push) is for you / your phone.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import io
import logging
import os
import time
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

from .config import load_config
from .history import HistoryStore
from .models import Snapshot
from .providers.home import HomeProvider
from .providers.homebridge import sensors_from_accessories
from .providers.mock import mock_devices, mock_scenes, mock_sensors
from .providers.connector import ConnectorProvider
from .providers.sensorpush import SensorPushProvider
from . import render

log = logging.getLogger("eink-hub")
TOAST_SECONDS = 45


class Hub:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.session: aiohttp.ClientSession | None = None
        self.sp: SensorPushProvider | ConnectorProvider | None = None
        self.home: HomeProvider | None = None
        self.tasks: list[asyncio.Task] = []
        self.toast = ("", 0.0)
        self.mock_seed = int(time.time() // 600)
        self.history = HistoryStore(cfg["sensorpush"].get("history_file", ""))

    @property
    def pages(self) -> list[str]:
        return [p for p in self.cfg["display"]["pages"] if p in render.PAGES] or ["sensors"]

    async def start(self, app: web.Application) -> None:
        self.session = aiohttp.ClientSession()
        self.home = HomeProvider(self.cfg, self.session)
        source = self.cfg["sensorpush"].get("source", "api")
        if self.cfg["sensorpush"].get("enabled") and source in ("api", "connector") and not self.cfg["mock"]:
            cls = ConnectorProvider if source == "connector" else SensorPushProvider
            self.sp = cls(self.cfg["sensorpush"], self.session, self.history)
            self.tasks.append(asyncio.create_task(self.sp.run()))
        if not self.cfg["mock"]:
            self.history.load()
            self.tasks.append(asyncio.create_task(self.home.run()))
            self.tasks.append(asyncio.create_task(self._history_loop()))

    def _homebridge_sensors(self):
        return sensors_from_accessories(self.home.hbc.services, self.cfg["sensorpush"])

    def record_live_history(self) -> None:
        """Homebridge source has no timestamps: sample it into the history ourselves."""
        if not self.sp and self.cfg["sensorpush"].get("enabled") and self.cfg["sensorpush"].get("source") == "homebridge":
            for r in self._homebridge_sensors():
                self.history.add_live(r.id, r.temperature_f, r.humidity)

    async def _history_loop(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(60)
            self.record_live_history()
            n += 1
            if n % 10 == 0:
                self.history.save()

    async def stop(self, app: web.Application) -> None:
        for t in self.tasks:
            t.cancel()
        self.history.save()
        if self.session:
            await self.session.close()

    def snapshot(self) -> Snapshot:
        if self.cfg["mock"]:
            return Snapshot(mock_sensors(self.mock_seed), mock_devices(), mock_scenes(), [])
        snap = Snapshot(devices=self.home.devices(), scenes=self.home.scenes())
        if self.sp:
            snap.sensors = self.sp.readings
            snap.status.append(self.sp.status)
        elif self.cfg["sensorpush"].get("enabled") and self.cfg["sensorpush"].get("source") == "homebridge":
            snap.sensors = self._homebridge_sensors()
        now = time.time()
        for r in snap.sensors:
            r.temp_24h, r.hum_24h, r.history_hours = self.history.summary(r.id, now)
        if self.home._hb_needed():
            snap.status.append(self.home.hb_status)
        if self.home.ha.get("url"):
            snap.status.append(self.home.status)
        return snap

    def context(self, page_index: int, sel: int, battery: int | None) -> render.Context:
        disp = self.cfg["display"]
        toast = self.toast[0] if time.time() - self.toast[1] < TOAST_SECONDS else ""
        return render.Context(title=disp["title"], units=disp["units"], tz=disp["timezone"],
                              stale_minutes=int(self.cfg["sensorpush"].get("stale_minutes", 30)),
                              page_titles=disp["page_titles"], battery=battery, page_index=page_index, page_count=len(self.pages),
                              selection=sel, toast=toast, now=datetime.now(timezone.utc))

    def frame(self, page_index: int, sel: int, battery: int | None, nw: int, nh: int,
              orientation: str | None = None):
        orientation = orientation or self.cfg["display"]["orientation"]
        pages = self.pages
        page_index %= len(pages)
        page = pages[page_index]
        snap = self.snapshot()
        items = render.selectable_count(page, snap)
        sel = sel if 0 <= sel < items else -1
        W, H = render.logical_size(orientation, nw, nh)
        img = render.render_size(page, snap, self.context(page_index, sel, battery), W, H,
                                 self.cfg["display"].get("margins") or (0, 0, 0, 0))
        return img, render.to_native(img, orientation), page, page_index, items


def _int(q, key, default):
    try:
        return int(q.get(key, default))
    except (TypeError, ValueError):
        return default


def _check(req: web.Request, token: str, header: str) -> None:
    if not token:
        return
    got = req.query.get("token") or req.headers.get(header) or ""
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        got = got or auth[7:]
    if not hmac.compare_digest(got, token):
        raise web.HTTPUnauthorized(text="bad token")


def make_app(cfg: dict) -> web.Application:
    hub = Hub(cfg)
    app = web.Application()
    app["hub"] = hub
    app.on_startup.append(hub.start)
    app.on_cleanup.append(hub.stop)
    dev_token = cfg["security"].get("device_token", "")
    push_token = cfg["security"].get("push_token", "")

    async def frame(req: web.Request):
        _check(req, dev_token, "X-Device-Token")
        q = req.query
        bat = q.get("bat")
        nw, nh = _int(q, "w", 800), _int(q, "h", 480)
        if nw % 8 or not (100 <= nw <= 2000) or not (100 <= nh <= 2000):
            raise web.HTTPBadRequest(text="bad size")
        _, native, page, idx, items = hub.frame(_int(q, "page", 0), _int(q, "sel", -1),
                                                int(bat) if bat and bat.isdigit() else None, nw, nh)
        body = render.pack_1bpp(native)
        return web.Response(body=body, content_type="application/octet-stream", headers={
            "X-Page-Count": str(len(hub.pages)), "X-Page-Index": str(idx), "X-Page-Id": page,
            "X-Item-Count": str(items), "X-Refresh-Seconds": str(cfg["display"]["refresh_seconds"]),
            "X-Frame-Hash": hashlib.sha1(body).hexdigest()[:16], "Cache-Control": "no-store"})

    async def action(req: web.Request):
        _check(req, dev_token, "X-Device-Token")
        pages = hub.pages
        page = pages[_int(req.query, "page", 0) % len(pages)]
        index = _int(req.query, "index", -1)
        try:
            if cfg["mock"]:
                snap = hub.snapshot()
                names = [s.name for s in snap.scenes] if page == "scenes" else [d.name for d in snap.devices]
                msg = f"(mock) {'Ran' if page == 'scenes' else 'Toggled'} {names[index]}"
            elif page == "scenes":
                msg = await hub.home.trigger_scene(index)
            elif page == "home":
                msg = await hub.home.toggle_device(index)
            else:
                raise ValueError("nothing to do on this page")
            ok = True
        except (IndexError, KeyError):
            ok, msg = False, "no such item"
        except Exception as e:
            log.warning("action failed: %s", e)
            ok, msg = False, f"Failed: {e}"[:70]
        hub.toast = (msg, time.time())
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 502)

    async def preview(req: web.Request):
        _check(req, dev_token, "X-Device-Token")
        page = req.match_info["page"]
        if page not in hub.pages:
            raise web.HTTPNotFound()
        logical, native, *_ = hub.frame(hub.pages.index(page), _int(req.query, "sel", -1), 87,
                                        _int(req.query, "w", 800), _int(req.query, "h", 480),
                                        req.query.get("orientation"))
        img = native if req.query.get("native") else logical
        buf = io.BytesIO()
        img.convert("L").save(buf, "PNG")
        return web.Response(body=buf.getvalue(), content_type="image/png", headers={"Cache-Control": "no-store"})

    async def index(req: web.Request):
        tok = f"?token={req.query['token']}" if req.query.get("token") else ""
        imgs = "".join(f'<figure><img src="/preview/{p}.png{tok}"><figcaption>{p}</figcaption></figure>'
                       for p in hub.pages)
        html = (f"<!doctype html><meta name=viewport content='width=device-width'><title>e-ink hub</title>"
                f"<style>body{{font:14px system-ui;margin:20px;background:#ddd}}figure{{display:inline-block;"
                f"margin:10px}}img{{border:1px solid #333;background:#fff;max-width:95vw}}</style>"
                f"<h1>e-ink hub</h1><p>{'MOCK DATA' if cfg['mock'] else ''} "
                f"<a href='/api/status{tok}'>status</a></p>{imgs}")
        return web.Response(text=html, content_type="text/html")

    async def status(req: web.Request):
        _check(req, dev_token, "X-Device-Token")
        snap = hub.snapshot()
        return web.json_response({
            "mock": cfg["mock"], "pages": hub.pages,
            "providers": [{"name": s.name, "ok": s.ok, "message": s.message,
                           "updated": s.updated.isoformat() if s.updated else None} for s in snap.status],
            "sensors": [{"name": s.name, "temperature_f": s.temperature_f, "humidity": s.humidity,
                         "observed": s.observed.isoformat() if s.observed else None} for s in snap.sensors],
            "devices": [{"name": d.name, "state": d.state, "controllable": d.controllable} for d in snap.devices],
            "scenes": [{"name": s.name, "available": s.available} for s in snap.scenes]})

    async def discover(req: web.Request):
        _check(req, dev_token, "X-Device-Token")
        which = req.match_info["which"]
        try:
            if which == "sensorpush":
                if not hub.sp:
                    raise web.HTTPNotFound(text="sensorpush not enabled")
                return web.json_response(await hub.sp.discover())
            if which == "homebridge":
                svcs = await hub.home.hbc.refresh()
                return web.json_response([{"name": s.get("serviceName"), "accessory": (s.get("accessoryInformation")
                                           or {}).get("Name"), "type": s.get("type"), "values": s.get("values")}
                                          for s in svcs])
            if which == "homeassistant":
                return web.json_response(await hub.home.discover())
        except web.HTTPException:
            raise
        except Exception as e:
            return web.json_response({"error": str(e)}, status=502)
        raise web.HTTPNotFound()

    async def push(req: web.Request):
        """iOS Shortcuts / scripts post state: {"key": "garage", "state": "Open"} or {"values": {...}}."""
        _check(req, push_token or dev_token, "X-Push-Token")
        if req.method == "GET":
            data = {"key": req.query.get("key"), "state": req.query.get("state")}
        else:
            data = await req.json()
        values = data.get("values") or ({data["key"]: data} if data.get("key") else {})
        for k, v in values.items():
            if isinstance(v, dict):
                v = {kk: vv for kk, vv in v.items() if kk != "key"}
            hub.home.push(str(k), v)
        return web.json_response({"ok": True, "updated": list(values)})

    app.router.add_get("/", index)
    app.router.add_get("/api/frame", frame)
    app.router.add_post("/api/action", action)
    app.router.add_get("/preview/{page}.png", preview)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/discover/{which}", discover)
    app.router.add_route("*", "/api/push", push)
    async def healthz(req: web.Request):
        return web.Response(text="ok")

    app.router.add_get("/healthz", healthz)
    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.environ.get("EINK_CONFIG", "config.yaml"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8077")))
    ap.add_argument("--mock", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(a.config)
    if a.mock:
        cfg["mock"] = True
    web.run_app(make_app(cfg), port=a.port)


if __name__ == "__main__":
    main()
