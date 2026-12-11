"""Plain data types shared by providers and the renderer."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class SensorReading:
    id: str
    name: str
    temperature_f: Optional[float] = None
    humidity: Optional[float] = None
    observed: Optional[datetime] = None  # timezone-aware UTC
    battery_v: Optional[float] = None
    # Gauge scale and alert thresholds (°F / %RH). Scale comes from config;
    # thresholds come from the SensorPush app's alert settings when enabled.
    temp_scale: tuple[float, float] = (40.0, 90.0)
    hum_scale: tuple[float, float] = (0.0, 100.0)
    temp_alert: Optional[tuple[Optional[float], Optional[float]]] = None
    hum_alert: Optional[tuple[Optional[float], Optional[float]]] = None
    age_known: bool = True  # False for sources without timestamps (Homebridge/HomeKit)
    group: str = ""  # section on the Climate page ("" = ungrouped)
    style: str = "temperature"  # which quantity leads the gauge: temperature | humidity
    # 24 h history (°F / %RH), filled by the hub from HistoryStore
    temp_24h: Optional[tuple[float, float]] = None
    hum_24h: Optional[tuple[float, float]] = None
    history_hours: float = 0.0

    def temp_out_of_range(self) -> bool:
        return _outside(self.temperature_f, self.temp_alert)

    def hum_out_of_range(self) -> bool:
        return _outside(self.humidity, self.hum_alert)


def _outside(v, bounds) -> bool:
    if v is None or not bounds:
        return False
    lo, hi = bounds
    return (lo is not None and v < lo) or (hi is not None and v > hi)


@dataclass
class Device:
    """One curated HomeKit-ish accessory as shown on the Home page."""
    key: str
    name: str
    kind: str = "other"  # light, switch, outlet, fan, lock, thermostat, contact, cover, sensor, other
    room: str = ""
    state: str = "?"  # short text: On / Off / Locked / Open / 68°F ...
    active: Optional[bool] = None  # True = "on/unlocked/open" -> drawn filled
    detail: str = ""  # secondary line, e.g. "Heat → 68°"
    controllable: bool = False
    available: bool = True


@dataclass
class Scene:
    key: str
    name: str
    available: bool = True


@dataclass
class ProviderStatus:
    name: str
    ok: bool = True
    message: str = ""
    updated: Optional[datetime] = None


@dataclass
class Snapshot:
    sensors: list[SensorReading] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    status: list[ProviderStatus] = field(default_factory=list)
