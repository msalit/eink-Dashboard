"""YAML config loading with ${ENV_VAR} substitution."""
from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

DEFAULTS: dict[str, Any] = {
    "display": {
        "title": "Home",
        "orientation": "portrait",  # portrait | portrait_flipped | landscape | landscape_flipped
        "units": "F",
        "timezone": "UTC",
        "refresh_seconds": 300,
        "margins": [0, 0, 0, 0],  # top, right, bottom, left (logical px) kept blank for the bezel; see page "calibrate"
        "pages": ["sensors", "home", "scenes"],
        "page_titles": {"sensors": "Climate", "home": "Home", "scenes": "Scenes"},
    },
    "security": {"device_token": "", "push_token": ""},
    "mock": False,
    "sensorpush": {
        "enabled": False,
        "email": "",
        "password": "",
        "poll_seconds": 120,
        "stale_minutes": 30,
        "use_alert_thresholds": True,
        "default_scale": {"temperature": [40, 90], "humidity": [0, 100]},
        "default_alerts": {},  # e.g. {temperature: [55, 85], humidity: [40, 60]}: limits for every sensor (lowest precedence)
        "alerts_exempt": [],  # sensor names/ids that never get limits or highlighting (e.g. Outdoors)
        "sensors": [],  # optional: [{match: "SensorPush name", label: "Short", temperature: [lo, hi], humidity: [lo, hi]}]
        "show_unlisted": True,
        "groups": [],  # optional sections: [{name, sensors: [names/ids], style: temperature|humidity, temperature: [lo, hi], humidity: [lo, hi]}]
        "source": "api",  # api = SensorPush cloud directly; connector = an existing LAN service; homebridge = Homebridge
        "connector_url": "",  # with source: connector, e.g. http://192.168.1.20:3000/sensors
        "history_file": "",  # e.g. /data/history.json to keep 24 h history across restarts
        "backfill_limit": 1500,  # samples per sensor requested for the 24 h backfill (source: api)
        "homebridge_filter": "",  # with source: homebridge, only accessories whose maker/model contains this
    },
    "homebridge": {"url": "", "username": "", "password": "", "otp": "", "poll_seconds": 30},
    "homeassistant": {"url": "", "token": "", "poll_seconds": 30, "verify_ssl": True},
    "homebridge_webhooks": {"url": ""},
    "devices": [],
    "scenes": [],
}


def _subst(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, list):
        return [_subst(v) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v) for k, v in value.items()}
    return value


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | os.PathLike | None) -> dict:
    data: dict = {}
    if path and Path(path).exists():
        data = yaml.safe_load(Path(path).read_text()) or {}
    cfg = _merge(copy.deepcopy(DEFAULTS), _subst(data))
    if os.environ.get("EINK_MOCK", "").lower() in ("1", "true", "yes"):
        cfg["mock"] = True
    return cfg
