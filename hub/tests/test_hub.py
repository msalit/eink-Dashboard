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


# ---- Homebridge (config-ui-x API) -------------------------------------------
def _svc(uid, aid, type_, name, values, acc="", maker="SensorPush"):
    return {"uniqueId": uid, "aid": aid, "type": type_, "serviceName": name, "values": values,
            "accessoryInformation": {"Name": acc or name, "Manufacturer": maker, "Model": "HT1"},
            "instance": {"username": "0E:AA:BB:CC:DD:EE"}}


HB_SERVICES = [
    _svc("u1", 2, "TemperatureSensor", "Wine Fridge", {"CurrentTemperature": 15.0}, "Wine Fridge"),
    _svc("u2", 2, "HumiditySensor", "Wine Fridge Humidity", {"CurrentRelativeHumidity": 62}, "Wine Fridge"),
    _svc("u3", 3, "TemperatureSensor", "Attic", {"CurrentTemperature": 30.0}),
    _svc("u4", 4, "Lightbulb", "Porch Light", {"On": 1, "Brightness": 40}, maker="Hue"),
    _svc("u5", 5, "Switch", "Scene Good Night", {"On": 0}, maker="homebridge-dummy"),
    _svc("u6", 6, "LockMechanism", "Front Door", {"LockCurrentState": 1, "LockTargetState": 1}, maker="Yale"),
]


def test_homebridge_sensor_merge():
    from app.providers.homebridge import sensors_from_accessories
    cfg = dict(SP_CFG, sensors=[{"match": "Wine Fridge", "temperature_alert": [45, 60]}])
    rs = sensors_from_accessories(HB_SERVICES, cfg)
    assert [r.name for r in rs] == ["Wine Fridge", "Attic"]
    assert rs[0].temperature_f == pytest.approx(59.0) and rs[0].humidity == 62
    assert not rs[0].age_known and not rs[0].temp_out_of_range()
    assert rs[1].temperature_f == pytest.approx(86.0) and rs[1].humidity is None


def test_homebridge_describe():
    from app.providers.homebridge import describe_service, toggle_command
    assert describe_service(HB_SERVICES[3]) == {"state": "On", "active": True, "detail": "40%"}
    assert describe_service(HB_SERVICES[5])["state"] == "Locked"
    assert toggle_command(HB_SERVICES[5]) == ("LockTargetState", 0)
    assert describe_service(HB_SERVICES[0], "F")["state"] == "59°"


async def test_homebridge_end_to_end(aiohttp_server, aiohttp_client):
    from aiohttp import web
    puts = []

    async def login(req):
        assert (await req.json()) == {"username": "admin", "password": "pw"}
        return web.json_response({"access_token": "HBTOK", "token_type": "Bearer"})

    async def accessories(req):
        assert req.headers["Authorization"] == "Bearer HBTOK"
        return web.json_response(HB_SERVICES)

    async def put(req):
        puts.append((req.match_info["uid"], await req.json()))
        return web.json_response({})

    fake = web.Application()
    fake.router.add_post("/api/auth/login", login)
    fake.router.add_get("/api/accessories", accessories)
    fake.router.add_put("/api/accessories/{uid}", put)
    server = await aiohttp_server(fake)

    cfg = load_config(None)
    cfg["homebridge"].update(url=str(server.make_url("")), username="admin", password="pw")
    cfg["sensorpush"].update(enabled=True, source="homebridge")
    cfg["devices"] = [{"name": "Porch", "homebridge": "Porch Light", "control": True},
                      {"name": "Front Door", "homebridge": "Front Door"}]
    cfg["scenes"] = [{"name": "Good Night", "homebridge": "Scene Good Night"}]
    client = await aiohttp_client(make_app(cfg))
    await client.app["hub"].home.refresh()

    st = await (await client.get("/api/status")).json()
    assert [s["name"] for s in st["sensors"]] == ["Attic", "Wine Fridge"]
    assert st["devices"][0] == {"name": "Porch", "state": "On", "controllable": True}
    assert st["devices"][1]["controllable"] is False  # read-only by default
    assert st["scenes"] == [{"name": "Good Night", "available": True}]

    r = await client.post("/api/action?page=2&index=0")
    assert (await r.json())["ok"]
    assert puts[-1] == ("u5", {"characteristicType": "On", "value": True})
    r = await client.post("/api/action?page=1&index=0")
    assert (await r.json())["ok"]
    assert puts[-1] == ("u4", {"characteristicType": "On", "value": False})
    r = await client.post("/api/action?page=1&index=1")
    assert r.status == 502  # lock is read-only
    hub = client.app["hub"]
    hub.record_live_history()  # Homebridge has no timestamps: the hub samples it itself
    t24, h24, _ = hub.history.summary("Wine Fridge")
    assert t24 == (pytest.approx(59.0), pytest.approx(59.0)) and h24 == (62, 62)
    r = await client.get("/api/frame?page=0")
    assert r.status == 200 and len(await r.read()) == 48000


# ---- 24 h history -----------------------------------------------------------------
def test_history_store(tmp_path):
    from app.history import HistoryStore
    now = 1_800_000_000.0
    h = HistoryStore(str(tmp_path / "h.json"))
    h.add("a", now - 30 * 3600, 99.0, 99.0)  # older than 24 h: pruned
    h.add("a", now - 20 * 3600, 60.0, 40.0)
    h.add("a", now - 10 * 3600, 70.0, 30.0)
    h.add("a", now - 10 * 3600, 70.0, 30.0)  # duplicate ignored
    h.add("a", now - 15 * 3600, 55.0, None)  # out of order
    t, hum, cov = h.summary("a", now)
    assert t == (55.0, 70.0) and hum == (30.0, 40.0) and cov == pytest.approx(20.0)
    h.save()
    h2 = HistoryStore(str(tmp_path / "h.json"))
    h2.load()
    assert h2.summary("a", now)[0] == (55.0, 70.0)
    assert h.summary("missing", now) == (None, None, 0.0)


async def test_sensorpush_backfill_then_incremental(aiohttp_server, monkeypatch):
    from aiohttp import ClientSession, web
    from app.history import HistoryStore
    from app.providers import sensorpush as sp

    bodies = []
    old = {"sensors": {"111.1": [
        {"observed": "2026-12-05T10:00:00.000Z", "temperature": 63.2, "humidity": 61.0},  # newest first
        {"observed": "2026-12-05T02:00:00.000Z", "temperature": 50.0, "humidity": 70.0}]}, "truncated": False}
    new = {"sensors": {"111.1": [{"observed": "2026-12-05T10:02:00.000Z", "temperature": 64.0, "humidity": 60.0}]}}

    async def ok(req):
        return web.json_response({"authorization": "A", "accesstoken": "T"})

    async def sensors(req):
        return web.json_response(SENSORS)

    async def samples(req):
        bodies.append(await req.json())
        return web.json_response(old if len(bodies) == 1 else new)

    app = web.Application()
    app.router.add_post("/api/v1/oauth/authorize", ok)
    app.router.add_post("/api/v1/oauth/accesstoken", ok)
    app.router.add_post("/api/v1/devices/sensors", sensors)
    app.router.add_post("/api/v1/samples", samples)
    server = await aiohttp_server(app)
    monkeypatch.setattr(sp, "API", str(server.make_url("/api/v1")))
    hist = HistoryStore()
    async with ClientSession() as s:
        p = sp.SensorPushProvider(dict(SP_CFG, email="e", password="p"), s, hist)
        await p.refresh()
        assert "startTime" in bodies[0] and bodies[0]["limit"] == 1500
        wine = next(r for r in p.readings if r.name == "Wine Fridge")
        assert wine.temperature_f == 63.2  # newest sample, not list order
        await p.refresh()
    assert bodies[1]["startTime"] == "2026-12-05T09:55:00.000Z"  # newest seen minus 5 min
    wine = next(r for r in p.readings if r.name == "Wine Fridge")
    assert wine.temperature_f == 64.0
    now = sp.parse_time("2026-12-05T10:05:00Z").timestamp()
    assert hist.summary("111.1", now)[0] == (50.0, 64.0)


async def test_frame_renders_ranges(aiohttp_client, mock_cfg):
    client = await aiohttp_client(make_app(mock_cfg))
    r = await client.get("/preview/sensors.png?token=s3cret")
    assert r.status == 200


async def test_connector_source(aiohttp_server):
    """source: connector reads GET /sensors from the existing sensorpush-google-home service."""
    from aiohttp import ClientSession, web
    from app.history import HistoryStore
    from app.providers.connector import ConnectorProvider
    from app.providers.sensorpush import parse_time

    replies = [
        (200, [{"id": "111.1", "name": "Wine Fridge", "type": "HT1", "temperature": 63.2, "humidity": 61.0,
                "observed": "2026-12-05T10:00:00.000Z"},
               {"id": "222.2", "name": "Attic", "type": "HTP.xw", "temperature": 80.1, "humidity": 22.5,
                "observed": "2026-12-05T10:01:00.000Z"}]),
        (500, {"error": "HTTP 503: upstream"}),
        (200, [{"id": "111.1", "name": "Wine Fridge", "type": "HT1", "temperature": 64.0, "humidity": 60.0,
                "observed": "2026-12-05T10:02:00.000Z", "active": True, "battery_voltage": 2.9,
                "alerts": {"humidity": {"enabled": True, "min": 50, "max": 70},
                           "temperature": {"enabled": True, "min": 40, "max": 70}}}]),  # Attic dropped out
    ]

    async def sensors(req):
        status, body = replies.pop(0)
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/sensors", sensors)
    server = await aiohttp_server(app)
    cfg = dict(SP_CFG, source="connector", connector_url=str(server.make_url("/sensors")),
               sensors=[{"match": "Wine Fridge", "label": "Wine", "temperature_alert": [45, 60]}])
    hist = HistoryStore()
    async with ClientSession() as s:
        p = ConnectorProvider(cfg, s, hist)
        await p.refresh()
        assert p.status.ok and [r.name for r in p.readings] == ["Wine", "Attic"]
        wine = p.readings[0]
        assert wine.temperature_f == 63.2 and wine.observed == parse_time("2026-12-05T10:00:00Z")
        assert wine.temp_alert == (45.0, 60.0) and wine.temp_out_of_range()  # limits from config only
        assert p.readings[1].temp_alert is None

        await p.refresh()  # connector error: keep last good data, report it
        assert not p.status.ok and "500" in p.status.message and p.readings[0].temperature_f == 63.2

        await p.refresh()
        assert p.status.ok
        assert [r.name for r in p.readings] == ["Wine", "Attic"]  # dropped sensor kept with its last reading
        assert p.readings[0].temperature_f == 64.0 and p.readings[1].temperature_f == 80.1
        assert p.readings[0].hum_alert == (50, 70) and p.readings[0].battery_v == 2.9  # app limits passed through
        assert p.readings[0].temp_alert == (45.0, 60.0)  # config still wins over the app
    now = parse_time("2026-12-05T10:05:00Z").timestamp()
    assert hist.summary("111.1", now)[0] == (63.2, 64.0)


def test_connector_wired_into_hub():
    import asyncio
    from app.providers.connector import ConnectorProvider
    from app.server import Hub
    cfg = load_config(None)
    cfg["sensorpush"].update(enabled=True, source="connector", connector_url="http://x/sensors")
    hub = Hub(cfg)

    async def go():
        await hub.start(None)
        try:
            assert isinstance(hub.sp, ConnectorProvider)
        finally:
            await hub.stop(None)
    asyncio.run(go())


def test_default_alerts_precedence():
    cfg = dict(SP_CFG, default_alerts={"temperature": [55, 85], "humidity": [40, 60]},
               sensors=[{"match": "Attic", "humidity_alert": [10, 30]}])
    rs = {r.name: r for r in build_readings(cfg, SENSORS, SAMPLES)}
    attic, wine = rs["Attic"], rs["Wine Fridge"]
    assert attic.temp_alert == (55.0, 85.0) and attic.hum_alert == (10.0, 30.0)  # per-sensor wins
    assert wine.temp_alert == (45, 60)  # enabled app alert wins over the default
    assert wine.hum_alert == (40.0, 60.0) and wine.hum_out_of_range()  # app humidity alert disabled -> default
    ex = {r.name: r for r in build_readings(dict(cfg, alerts_exempt=["attic"]), SENSORS, SAMPLES)}
    assert ex["Attic"].temp_alert is None and ex["Attic"].hum_alert is None and not ex["Attic"].hum_out_of_range()
    assert [r.name for r in build_readings(dict(cfg, alerts_exempt=["attic"]), SENSORS, SAMPLES)][0] == "Attic"
    off = {r.name: r for r in build_readings(dict(cfg, use_alert_thresholds=False), SENSORS, SAMPLES)}
    assert off["Wine Fridge"].temp_alert == (55.0, 85.0)


def test_groups_order_scale_and_render():
    cfg = dict(SP_CFG, default_alerts={"temperature": [55, 85], "humidity": [40, 60]}, groups=[
        {"name": "Guitars", "style": "humidity", "humidity": [20, 80], "sensors": ["Wine Fridge"]},
        {"name": "Rooms", "sensors": ["222.2"]},  # by id
    ])
    rs = build_readings(cfg, SENSORS, SAMPLES)
    assert [(r.name, r.group, r.style) for r in rs] == [("Wine Fridge", "Guitars", "humidity"),
                                                        ("Attic", "Rooms", "temperature")]
    assert rs[0].hum_scale == (20.0, 80.0) and rs[1].hum_scale == (0.0, 100.0)
    ctx = render.Context(now=datetime(2026, 12, 5, 10, 2, tzinfo=timezone.utc))
    img = render.render_size("sensors", render.Snapshot(sensors=rs), ctx, 480, 800)
    assert img.size == (480, 800)


def test_margins_and_calibrate_page():
    ctx = render.Context(now=datetime(2026, 12, 5, 10, 2, tzinfo=timezone.utc))
    snap = render.Snapshot()
    img = render.render_size("sensors", snap, ctx, 480, 800, margins=(10, 30, 0, 0))
    assert img.size == (480, 800)
    assert all(img.getpixel((x, 5)) == 1 for x in range(480))  # top margin left white
    assert all(img.getpixel((470, y)) == 1 for y in range(800))  # right margin left white
    assert img.getpixel((5, 20)) == 0  # header bar starts below the top margin
    cal = render.render_size("calibrate", snap, ctx, 480, 800, margins=(10, 30, 0, 0))
    assert cal.getpixel((0, 0)) == 0  # calibration ignores margins: border on the true edge
