"""Rolling 24-hour history per sensor, for the gauges' 24 h range bars.

Fed with real sample timestamps by the SensorPush API source (backfilled at
startup), or with poll-time snapshots for sources that have no timestamps
(Homebridge). Optionally persisted to a JSON file so a restart doesn't lose it.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)
WINDOW_S = 24 * 3600


class HistoryStore:
    def __init__(self, path: str = "", window_s: int = WINDOW_S):
        self.path = path
        self.window_s = window_s
        self.data: dict[str, deque] = {}  # id -> deque[(epoch, temp_f|None, rh|None)] in time order
        self.last_live: dict[str, float] = {}
        self.dirty = False

    def add(self, sid: str, ts: float, temp_f: Optional[float], rh: Optional[float]) -> None:
        if temp_f is None and rh is None:
            return
        q = self.data.setdefault(sid, deque())
        if q and ts <= q[-1][0]:
            if ts == q[-1][0] or any(p[0] == ts for p in q):
                return  # duplicate sample
            q.append((ts, temp_f, rh))
            self.data[sid] = deque(sorted(q))  # rare: out-of-order backfill
        else:
            q.append((ts, temp_f, rh))
        self.dirty = True

    def add_live(self, sid: str, temp_f, rh, now: Optional[float] = None, min_spacing_s: int = 120) -> None:
        """Record a timestamp-less reading at most every min_spacing_s."""
        now = now or time.time()
        if now - self.last_live.get(sid, 0) >= min_spacing_s:
            self.last_live[sid] = now
            self.add(sid, now, temp_f, rh)

    def prune(self, now: Optional[float] = None) -> None:
        cutoff = (now or time.time()) - self.window_s
        for q in self.data.values():
            while q and q[0][0] < cutoff:
                q.popleft()
                self.dirty = True

    def summary(self, sid: str, now: Optional[float] = None):
        """-> (temp_range, hum_range, coverage_hours) or (None, None, 0)."""
        self.prune(now)
        q = self.data.get(sid)
        if not q:
            return None, None, 0.0
        ts = [p[1] for p in q if p[1] is not None]
        hs = [p[2] for p in q if p[2] is not None]
        cov = ((now or time.time()) - q[0][0]) / 3600
        return ((min(ts), max(ts)) if ts else None, (min(hs), max(hs)) if hs else None, min(24.0, cov))

    # ---- persistence ----------------------------------------------------------
    def load(self) -> None:
        if not self.path or not Path(self.path).exists():
            return
        try:
            raw = json.loads(Path(self.path).read_text())
            for sid, pts in raw.items():
                self.data[sid] = deque(tuple(p) for p in pts)
            self.prune()
            log.info("loaded history for %d sensors", len(self.data))
        except Exception as e:  # a corrupt file shouldn't stop the hub
            log.warning("could not load history %s: %s", self.path, e)

    def save(self) -> None:
        if not self.path or not self.dirty:
            return
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path + ".tmp"
            Path(tmp).write_text(json.dumps({k: list(v) for k, v in self.data.items()}))
            os.replace(tmp, self.path)
            self.dirty = False
        except Exception as e:
            log.warning("could not save history %s: %s", self.path, e)
