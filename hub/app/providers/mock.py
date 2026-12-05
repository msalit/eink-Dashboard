"""Fake data for previews and development (EINK_MOCK=1). Names are placeholders."""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

from ..models import Device, Scene, SensorReading

_NAMES = [
    ("Living Room", 68, 42), ("Kitchen", 71, 38), ("Bedroom", 66, 45), ("Office", 70, 40),
    ("Basement", 62, 55), ("Garage", 48, 50), ("Attic", 84, 30), ("Crawlspace", 58, 68),
    ("Freezer", -2, 60), ("Fridge", 37, 70), ("Wine Cellar", 55, 65), ("Guest Room", 67, 43),
    ("Outdoors", 41, 72), ("Workshop", 60, 47), ("Instrument Room", 69, 47), ("Server Closet", 79, 28),
]


def mock_sensors(seed: int | None = None) -> list[SensorReading]:
    rnd = random.Random(seed)
    now = datetime.now(timezone.utc)
    out = []
    for i, (name, t, h) in enumerate(_NAMES):
        r = SensorReading(id=f"mock{i}", name=name,
                          temperature_f=round(t + rnd.uniform(-1.5, 1.5) + math.sin(i), 1),
                          humidity=round(h + rnd.uniform(-3, 3), 1),
                          observed=now - timedelta(minutes=rnd.randint(0, 4)), battery_v=3.0)
        span_t, span_h = (1.5 if name in ("Freezer", "Fridge", "Wine Cellar") else rnd.uniform(3, 12)), rnd.uniform(4, 15)
        r.temp_24h = (r.temperature_f - span_t * rnd.uniform(0.2, 0.8), r.temperature_f + span_t * rnd.uniform(0.1, 0.6))
        r.hum_24h = (r.humidity - span_h * rnd.uniform(0.2, 0.8), r.humidity + span_h * rnd.uniform(0.1, 0.6))
        r.history_hours = 24.0
        if name == "Freezer":
            r.temp_scale, r.temp_alert = (-20, 40), (None, 10)
            r.temp_24h = (r.temperature_f - 2, 14.0)  # a defrost spike above the limit overnight
        elif name == "Fridge":
            r.temp_scale, r.temp_alert = (25, 50), (33, 41)
        elif name == "Instrument Room":
            r.hum_alert = (40, 55)
        elif name == "Server Closet":
            r.temp_alert = (None, 78)  # deliberately out of range in the preview
        elif name == "Crawlspace":
            r.observed = now - timedelta(hours=3)  # deliberately stale in the preview
            r.history_hours = 9.0  # and with partial history
        out.append(r)
    return out


def mock_devices() -> list[Device]:
    return [
        Device("0", "Front Door", "lock", "Entry", "Locked", False),
        Device("1", "Back Door", "lock", "Kitchen", "Unlocked", True),
        Device("2", "Garage Door", "cover", "Garage", "Closed", False),
        Device("3", "Thermostat", "thermostat", "Hall", "68°", True, "Heat → 68°"),
        Device("4", "Kitchen Lights", "light", "Kitchen", "On", True, "80%", controllable=True),
        Device("5", "Porch Light", "light", "Outside", "Off", False, controllable=True),
        Device("6", "Living Lamp", "light", "Living", "On", True, "40%", controllable=True),
        Device("7", "Fan", "fan", "Bedroom", "Off", False, controllable=True),
        Device("8", "Coffee", "switch", "Kitchen", "Off", False, controllable=True),
        Device("9", "Patio Door", "contact", "Living", "Closed", False),
        Device("10", "Basement Leak", "contact", "Basement", "Dry", False),
        Device("11", "Hallway Motion", "contact", "Hall", "Clear", False),
    ]


def mock_scenes() -> list[Scene]:
    return [Scene(str(i), n) for i, n in enumerate(
        ["Good Morning", "Leave Home", "Arrive Home", "Movie Time", "Dinner", "Good Night"])]
