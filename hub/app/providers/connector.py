"""SensorPush readings from an existing SensorPush "connector" service on the LAN.

For a home that already runs a small service polling the SensorPush cloud (here: the
sensorpush-google-home Node/Express app), so the hub doesn't need a second login and poller.

  GET <connector_url>   (e.g. http://tank:3000/sensors, no auth)
  -> 200 [{"id": "123.456", "name": "Attic", "type": "HT1",
           "temperature": 71.2, "humidity": 40.1, "observed": "2026-12-05T10:00:00.000Z"}, ...]
  -> 500 {"error": "..."} when the connector can't reach SensorPush

Optional per row (newer connector): "alerts" ({temperature|humidity: {enabled, min, max}}, as in
SensorPush's /devices/sensors) and "battery_voltage". With alerts, the app's limits are drawn like
source: api; without, set them per sensor in config (temperature_alert / humidity_alert).

Temperatures are °F. The connector caches for 60 s and only lists sensors that have a reading.
It has no history: the hub builds the 24 h bars from the readings' own timestamps as it polls
(no backfill, so they fill over the first day).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import aiohttp

from ..models import ProviderStatus, SensorReading
from .sensorpush import build_readings, parse_time

log = logging.getLogger(__name__)


def split_connector(rows: list) -> tuple[dict, dict]:
    """Connector rows -> (sensors_meta, samples) in the SensorPush API shapes build_readings takes."""
    meta: dict = {}
    samples: dict = {}
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        sid = str(row["id"])
        meta[sid] = {"name": row.get("name") or sid, "type": row.get("type")}
        for k in ("alerts", "battery_voltage"):  # newer connectors pass these through from SensorPush
            if row.get(k) is not None:
                meta[sid][k] = row[k]
        samples[sid] = [{"observed": row.get("observed"), "temperature": row.get("temperature"),
                         "humidity": row.get("humidity")}]
    return meta, {"sensors": samples}


class ConnectorProvider:
    name = "SensorPush"

    def __init__(self, cfg: dict, session: aiohttp.ClientSession, history=None):
        self.cfg = cfg
        self.session = session
        self.history = history
        self.meta: dict = {}  # last seen id -> {name, type}; kept so a sensor that drops out still shows
        self.latest: dict[str, dict] = {}
        self.readings: list[SensorReading] = []
        self.status = ProviderStatus(self.name, ok=False, message="starting")

    @property
    def url(self) -> str:
        return (self.cfg.get("connector_url") or "").strip()

    async def fetch(self) -> list:
        if not self.url:
            raise RuntimeError("sensorpush.connector_url not set")
        async with self.session.get(self.url, headers={"Accept": "application/json"},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                err = data.get("error") if isinstance(data, dict) else data
                raise RuntimeError(f"connector HTTP {r.status}: {err}"[:120])
            if not isinstance(data, list):
                raise RuntimeError("connector returned an unexpected shape (expected a list)")
            return data

    async def refresh(self) -> None:
        try:
            rows = await self.fetch()
            meta, samples = split_connector(rows)
            self.meta.update(meta)
            for sid, (p,) in samples["sensors"].items():
                obs = parse_time(p.get("observed"))
                cur = parse_time((self.latest.get(sid) or {}).get("observed"))
                if obs is not None and (cur is None or obs > cur):
                    self.latest[sid] = p
                    if self.history is not None:
                        self.history.add(sid, obs.timestamp(), p.get("temperature"), p.get("humidity"))
            self.readings = build_readings(self.cfg, self.meta,
                                           {"sensors": {k: [v] for k, v in self.latest.items()}})
            self.status = ProviderStatus(self.name, True, f"{len(rows)} sensors via connector",
                                         datetime.now(timezone.utc))
        except Exception as e:  # keep last good data; the STALE marker shows if it goes on too long
            log.warning("SensorPush connector refresh failed: %s", e)
            self.status = ProviderStatus(self.name, False, str(e)[:80], self.status.updated)

    async def run(self) -> None:
        interval = max(30, int(self.cfg.get("poll_seconds", 120)))
        while True:
            await self.refresh()
            await asyncio.sleep(interval)

    async def discover(self) -> list[dict]:
        rows = await self.fetch()
        return [{"id": r.get("id"), "name": r.get("name"), "type": r.get("type"),
                 "temperature_f": r.get("temperature"), "humidity": r.get("humidity"),
                 "observed": r.get("observed")} for r in rows if isinstance(r, dict)]
