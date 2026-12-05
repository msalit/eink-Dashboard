from datetime import datetime, timezone

import pytest
from PIL import Image

from app import render
from app.config import DEFAULTS, load_config
from app.providers.home import describe_ha_state
from app.providers.sensorpush import build_readings
from app.server import make_app

SP_CFG = dict(DEFAULTS["sensorpush"])

SENSORS = {
    "111.1": {"name": "Wine Fridge", "active": True, "battery_voltage": 2.9,
              "alerts": {"temperature": {"enabled": True, "min": 45, "max": 60},
                         "humidity": {"enabled": False, "min": 0, "max": 100}}},
    "222.2": {"name": "Attic", "active": True, "alerts": {}},
    "333.3": {"name": "Old", "active": False},
}
SAMPLES = {"sensors": {
    "111.1": [{"observed": "2026-12-05T10:00:00.000Z", "temperature": 63.2, "humidity": 61.0}],
    "222.2": [{"observed": "2026-12-05T10:01:00.000Z", "temperature": 80.1, "humidity": 22.5}],
}}


def test_build_readings_basic():
    rs = build_readings(SP_CFG, SENSORS, SAMPLES)
    assert [r.name for r in rs] == ["Attic", "Wine Fridge"]  # inactive dropped, sorted by name
    wine = rs[1]
    assert wine.temperature_f == 63.2 and wine.humidity == 61.0
    assert wine.observed == datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    assert wine.temp_alert == (45, 60) and wine.temp_out_of_range()
    assert wine.hum_alert is None and not wine.hum_out_of_range()


def test_build_readings_order_and_overrides():
    cfg = dict(SP_CFG, show_unlisted=False, sensors=[
        {"match": "wine fridge", "label": "Wine", "temperature": [40, 70], "temperature_alert": [50, 65]},
        {"match": "Missing One"},
    ])
    rs = build_readings(cfg, SENSORS, SAMPLES)
    assert [r.name for r in rs] == ["Wine", "Missing One"]
    assert rs[0].temp_scale == (40.0, 70.0) and rs[0].temp_alert == (50.0, 65.0)
    assert not rs[0].temp_out_of_range()
    assert rs[1].temperature_f is None


def test_ha_state_mapping():
    assert describe_ha_state({"entity_id": "lock.front", "state": "locked"})["active"] is False
    assert describe_ha_state({"entity_id": "light.k", "state": "on", "attributes": {"brightness": 255}}) == \
        {"state": "On", "active": True, "detail": "100%"}
    c = describe_ha_state({"entity_id": "climate.x", "state": "heat",
                           "attributes": {"current_temperature": 67.6, "temperature": 68}})
    assert c["state"] == "68°" and c["detail"] == "Heat → 68°"
    assert describe_ha_state({"entity_id": "binary_sensor.d", "state": "on",
                              "attributes": {"device_class": "door"}})["state"] == "Open"
    assert describe_ha_state({"entity_id": "switch.x", "state": "unavailable"})["available"] is False


def test_portrait_rotation_matches_crosspoint_mapping():
    # CrossPoint GfxRenderer (Portrait): logical (x, y) -> panel (y, H-1-x), H = 480.
    img = Image.new("1", (480, 800), 1)
    img.putpixel((10, 20), 0)
    native = render.to_native(img, "portrait")
    assert native.size == (800, 480)
    assert native.getpixel((20, 480 - 1 - 10)) == 0


def test_pack_bits_white_is_one():
    img = Image.new("1", (16, 1), 1)
    img.putpixel((0, 0), 0)
    assert render.pack_1bpp(img) == bytes([0x7F, 0xFF])


@pytest.fixture
def mock_cfg(tmp_path):
    cfg = load_config(None)
    cfg["mock"] = True
    cfg["security"]["device_token"] = "s3cret"
    return cfg


async def test_frame_endpoint(aiohttp_client, mock_cfg):
    client = await aiohttp_client(make_app(mock_cfg))
    r = await client.get("/api/frame?page=0")
    assert r.status == 401
    r = await client.get("/api/frame?page=0&bat=55&token=s3cret")
    assert r.status == 200
    body = await r.read()
    assert len(body) == 800 * 480 // 8
    assert r.headers["X-Page-Count"] == "3" and r.headers["X-Page-Id"] == "sensors"
    assert r.headers["X-Item-Count"] == "0"
    r = await client.get("/api/frame?page=2&sel=1", headers={"X-Device-Token": "s3cret"})
    assert r.headers["X-Page-Id"] == "scenes" and r.headers["X-Item-Count"] == "6"
    # X3-sized panel
    r = await client.get("/api/frame?page=1&w=792&h=528&token=s3cret")
    assert len(await r.read()) == 792 * 528 // 8


async def test_action_and_push(aiohttp_client, mock_cfg):
    client = await aiohttp_client(make_app(mock_cfg))
    r = await client.post("/api/action?page=2&index=3&token=s3cret")
    j = await r.json()
    assert j["ok"] and "Movie Time" in j["message"]
    r = await client.post("/api/action?page=2&index=99&token=s3cret")
    assert r.status == 502
    r = await client.post("/api/push?token=s3cret", json={"key": "garage", "state": "Open"})
    assert (await r.json())["updated"] == ["garage"]
    r = await client.get("/preview/home.png?token=s3cret")
    assert r.status == 200 and r.content_type == "image/png"


async def test_sensorpush_auth_flow(aiohttp_server, monkeypatch):
    """Fake SensorPush API that only accepts 'Bearer <token>' to exercise the fallback."""
    from aiohttp import ClientSession, web
    from app.providers import sensorpush as sp

    seen = []

    async def authorize(req):
        b = await req.json()
        assert b == {"email": "a@b.c", "password": "pw"}
        return web.json_response({"authorization": "AUTHCODE"})

    async def token(req):
        assert (await req.json()) == {"authorization": "AUTHCODE"}
        return web.json_response({"accesstoken": "TOK"})

    def guarded(payload):
        async def h(req):
            seen.append(req.headers.get("Authorization"))
            if req.headers.get("Authorization") != "Bearer TOK":
                return web.Response(status=401)
            return web.json_response(payload)
        return h

    app = web.Application()
    app.router.add_post("/api/v1/oauth/authorize", authorize)
    app.router.add_post("/api/v1/oauth/accesstoken", token)
    app.router.add_post("/api/v1/devices/sensors", guarded(SENSORS))
    app.router.add_post("/api/v1/samples", guarded(SAMPLES))
    server = await aiohttp_server(app)
    monkeypatch.setattr(sp, "API", str(server.make_url("/api/v1")))
    async with ClientSession() as s:
        p = sp.SensorPushProvider(dict(SP_CFG, email="a@b.c", password="pw"), s)
        await p.refresh()
    assert p.status.ok, p.status.message
    assert [r.name for r in p.readings] == ["Attic", "Wine Fridge"]
    assert seen[0] == "TOK" and "Bearer TOK" in seen
