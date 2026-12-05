"""Render mock-data previews of every page to PNG: python -m tools.preview OUTDIR"""
import sys
from pathlib import Path

from app import render
from app.models import Snapshot
from app.providers.mock import mock_devices, mock_scenes, mock_sensors

out = Path(sys.argv[1] if len(sys.argv) > 1 else "previews")
out.mkdir(parents=True, exist_ok=True)
snap = Snapshot(mock_sensors(1), mock_devices(), mock_scenes(), [])
for orient in ("portrait", "landscape"):
    W, H = render.logical_size(orient)
    for i, page in enumerate(("sensors", "home", "scenes")):
        ctx = render.Context(title="Home", tz="America/Denver", battery=87, page_index=i, page_count=3,
                             selection=-1 if page == "sensors" else 4 if page == "home" else 3,
                             toast="Ran “Movie Time”" if page == "scenes" else "")
        render.render_size(page, snap, ctx, W, H).convert("L").save(out / f"{orient}_{page}.png")
print("wrote", out)
