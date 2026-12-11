"""Pillow renderer: dashboards drawn as 1-bit images for an e-ink panel.

Pages are drawn in a *logical* orientation (portrait 480x800 by default), then
rotated into the panel's native framebuffer layout (800x480 on the X4, rows of
100 bytes, MSB = leftmost pixel, bit 1 = white).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from .models import Device, Scene, SensorReading, Snapshot, _outside

BLACK, WHITE = 0, 1
FONT_DIRS = [Path(__file__).parent / "fonts", Path("/usr/share/fonts/truetype/dejavu"),
             Path("/usr/share/fonts/dejavu"), Path("/usr/share/fonts/TTF"),
             Path.home() / "Library/Fonts", Path("/Library/Fonts")]  # macOS (e.g. brew install --cask font-dejavu)

# Native panel orientation -> how a logical page is turned into it.
# Mapping verified against CrossPoint's GfxRenderer::rotateCoordinates for the X4:
# logical portrait (x, y) -> panel (y, H-1-x), i.e. rotate 90° counter-clockwise.
ORIENTATIONS = {
    "portrait": Image.Transpose.ROTATE_90,
    "portrait_flipped": Image.Transpose.ROTATE_270,
    "landscape": None,
    "landscape_flipped": Image.Transpose.ROTATE_180,
}


@lru_cache(maxsize=128)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in FONT_DIRS:
        if (d / name).exists():
            return ImageFont.truetype(str(d / name), size)
    return ImageFont.load_default(size)


def text_w(d: ImageDraw.ImageDraw, s: str, f) -> int:
    return int(d.textlength(s, font=f))


def fit_font(d, s: str, max_w: int, start: int, minimum: int = 9, bold: bool = False):
    size = start
    while size > minimum and text_w(d, s, font(size, bold)) > max_w:
        size -= 1
    return font(size, bold)


def ellipsize(d, s: str, f, max_w: int) -> str:
    if text_w(d, s, f) <= max_w:
        return s
    while s and text_w(d, s + "…", f) > max_w:
        s = s[:-1]
    return s.rstrip() + "…"


def center_text(d, cx: float, y: float, s: str, f, fill=BLACK, anchor="mt") -> None:
    d.text((cx, y), s, font=f, fill=fill, anchor=anchor)


@dataclass
class Context:
    title: str = "Home"
    units: str = "F"
    tz: str = "UTC"
    stale_minutes: int = 30
    battery: Optional[int] = None  # e-reader battery %
    page_index: int = 0
    page_count: int = 1
    selection: int = -1
    toast: str = ""
    statuses: list = field(default_factory=list)
    page_titles: dict = field(default_factory=lambda: {"sensors": "Climate", "home": "Home", "scenes": "Scenes"})
    now: Optional[datetime] = None

    def local_now(self) -> datetime:
        n = self.now or datetime.now(timezone.utc)
        try:
            return n.astimezone(ZoneInfo(self.tz))
        except Exception:
            return n


# --------------------------------------------------------------------- chrome
HEADER_H, FOOTER_H = 46, 30


def draw_header(d, W: int, ctx: Context, subtitle: str, page: str = "") -> None:
    d.rectangle([0, 0, W, HEADER_H - 1], fill=BLACK)
    title = ctx.page_titles.get(page) or ctx.title
    # The X4C's top few pixel rows are hidden under the bezel (2026-12-10 photo): keep text >= 10 px down.
    d.text((12, HEADER_H // 2 + 3), title, font=font(24, True), fill=WHITE, anchor="lm")
    now = ctx.local_now()
    clock = now.strftime("%-I:%M %p").lower() if hasattr(now, "strftime") else ""
    date = now.strftime("%a %b %-d")
    d.text((W - 12, 19), clock, font=font(17, True), fill=WHITE, anchor="rm")
    d.text((W - 12, 37), date, font=font(12), fill=WHITE, anchor="rm")
    tw = text_w(d, title, font(24, True))
    sub_f = font(13)
    room = W - 12 - max(text_w(d, clock, font(17, True)), text_w(d, date, font(12))) - (24 + tw) - 12
    if subtitle and room > 40:
        d.text((24 + tw, HEADER_H // 2 + 5), ellipsize(d, subtitle, sub_f, room), font=sub_f, fill=WHITE,
               anchor="lm")


def draw_battery(d, x: int, y: int, pct: Optional[int]) -> int:
    w, h = 26, 12
    d.rectangle([x, y, x + w, y + h], outline=BLACK, width=2)
    d.rectangle([x + w + 1, y + 3, x + w + 3, y + h - 3], fill=BLACK)
    if pct is not None:
        fill = int((w - 4) * max(0, min(100, pct)) / 100)
        if fill > 0:
            d.rectangle([x + 2, y + 2, x + 2 + fill, y + h - 2], fill=BLACK)
        d.text((x + w + 8, y + h // 2), f"{pct}%", font=font(12), fill=BLACK, anchor="lm")
        return x + w + 8 + text_w(d, f"{pct}%", font(12))
    return x + w + 4


def draw_footer(d, W: int, H: int, ctx: Context, hint: str) -> None:
    y0 = H - FOOTER_H
    d.line([0, y0, W, y0], fill=BLACK, width=2)
    cy = y0 + FOOTER_H // 2
    x = draw_battery(d, 10, cy - 6, ctx.battery) + 10
    # page dots
    n = ctx.page_count
    if n > 1:
        gap = 16
        sx = W // 2 - (n - 1) * gap // 2
        for i in range(n):
            r = 5 if i == ctx.page_index else 3
            if i == ctx.page_index:
                d.ellipse([sx + i * gap - r, cy - r, sx + i * gap + r, cy + r], fill=BLACK)
            else:
                d.ellipse([sx + i * gap - r, cy - r, sx + i * gap + r, cy + r], outline=BLACK, width=1)
    right = ctx.toast or next((f"{s.name}: {s.message}" for s in ctx.statuses if not s.ok), "") or hint
    f = font(12, bool(ctx.toast or right != hint))
    max_w = W - 10 - (W // 2 + (n * 8) + 12)
    right = ellipsize(d, right, f, max(40, max_w))
    if ctx.toast or right != hint:
        tw = text_w(d, right, f)
        d.rectangle([W - 16 - tw, y0 + 5, W - 4, H - 5], fill=BLACK)
        d.text((W - 10, cy), right, font=f, fill=WHITE, anchor="rm")
    else:
        d.text((W - 10, cy), right, font=f, fill=BLACK, anchor="rm")


# --------------------------------------------------------------------- gauges
def best_grid(n: int, W: int, H: int, target_aspect: float = 0.8) -> tuple[int, int]:
    best, best_score = (1, n), 1e9
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        cw, ch = W / cols, H / rows
        score = abs(math.log((cw / ch) / target_aspect)) + 0.15 * (cols * rows - n)
        if score < best_score:
            best, best_score = (cols, rows), score
    return best


def fmt_temp(t_f: Optional[float], units: str) -> str:
    if t_f is None:
        return "—"
    v = (t_f - 32) * 5 / 9 if units.upper() == "C" else t_f
    return f"{v:.0f}" if abs(v) >= 100 else f"{v:.1f}"


def to_units(t_f: float, units: str) -> float:
    return (t_f - 32) * 5 / 9 if units.upper() == "C" else t_f


def age_text(observed: Optional[datetime], now: datetime) -> str:
    if not observed:
        return "no data"
    m = max(0, int((now - observed).total_seconds() // 60))
    if m < 1:
        return "now"
    if m < 60:
        return f"{m}m"
    if m < 48 * 60:
        return f"{m // 60}h"
    return f"{m // 1440}d"


ARC_START, ARC_SWEEP = 150.0, 240.0  # PIL angles: 0° = 3 o'clock, clockwise
GAUGE_NAME_H = 20
GAUGE_BELOW = 18 + 18 + 18 + 18  # scale labels, 24 h temp bar, humidity bar, age row


def gauge_radius(w: float, h: float) -> int:
    """Largest arc radius that fits a cell: name strip + arc (to sin 30° below centre) + rows."""
    return max(14, int(min(w / 2 - 10, (h - GAUGE_NAME_H - 10 - GAUGE_BELOW) / 1.5)))


def sensor_grid(n: int, W: float, H: float) -> tuple[int, int]:
    best, best_key = (1, n), None
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        key = (gauge_radius(W / cols, H / rows), -(cols * rows - n))
        if best_key is None or key > best_key:
            best, best_key = (cols, rows), key
    return best


def _frac(v, lo, hi) -> float:
    if v is None or hi == lo:
        return 0.0
    return max(0.0, min(1.0, (v - lo) / (hi - lo)))


def _polar(cx, cy, r, deg):
    a = math.radians(deg)
    return cx + r * math.cos(a), cy + r * math.sin(a)


def draw_gauge(d, x: int, y: int, w: int, h: int, r: SensorReading, ctx: Context) -> None:
    now = ctx.now or datetime.now(timezone.utc)
    alarm = r.temp_out_of_range() or r.hum_out_of_range()
    stale = r.age_known and (r.observed is None or (now - r.observed).total_seconds() > ctx.stale_minutes * 60)
    if not r.age_known and r.temperature_f is None and r.humidity is None:
        stale = True  # listed but not found in the source
    pad = 5
    # cell frame
    d.rounded_rectangle([x + 2, y + 2, x + w - 3, y + h - 3], radius=8, outline=BLACK, width=3 if alarm else 1)

    # name strip
    name_f = fit_font(d, r.name, w - 2 * pad - 6, 15, 10, bold=True)
    name = ellipsize(d, r.name, name_f, w - 2 * pad - 6)
    nh = GAUGE_NAME_H
    if alarm:
        d.rounded_rectangle([x + 2, y + 2, x + w - 3, y + 2 + nh], radius=8, fill=BLACK)
        d.rectangle([x + 2, y + 2 + nh - 8, x + w - 3, y + 2 + nh], fill=BLACK)
        center_text(d, x + w / 2, y + 2 + nh / 2 + 1, name, name_f, WHITE, "mm")
    else:
        center_text(d, x + w / 2, y + 2 + nh / 2 + 1, name, name_f, BLACK, "mm")

    R = gauge_radius(w, h)
    cx = x + w / 2
    extra = h - (GAUGE_NAME_H + 10 + 1.5 * R + GAUGE_BELOW)
    cy = y + GAUGE_NAME_H + 8 + R + max(0, extra) / 3
    th = max(6, int(R * 0.2))  # filled arc thickness
    box = [cx - R, cy - R, cx + R, cy + R]
    hum_first = r.style == "humidity"
    # primary quantity drives the arc and the big number; the other gets the second bar
    if hum_first:
        p_val, p_scale, p_alert, p_24h = r.humidity, r.hum_scale, r.hum_alert, r.hum_24h
        s_val, s_scale, s_alert, s_24h = r.temperature_f, r.temp_scale, r.temp_alert, r.temp_24h
    else:
        p_val, p_scale, p_alert, p_24h = r.temperature_f, r.temp_scale, r.temp_alert, r.temp_24h
        s_val, s_scale, s_alert, s_24h = r.humidity, r.hum_scale, r.hum_alert, r.hum_24h
    lo, hi = p_scale
    # track
    d.arc(box, ARC_START, ARC_START + ARC_SWEEP, fill=BLACK, width=2)
    inner = [cx - R + th, cy - R + th, cx + R - th, cy + R - th]
    d.arc(inner, ARC_START, ARC_START + ARC_SWEEP, fill=BLACK, width=1)
    # end caps
    for deg in (ARC_START, ARC_START + ARC_SWEEP):
        d.line([_polar(cx, cy, R - th, deg), _polar(cx, cy, R, deg)], fill=BLACK, width=2)
    if p_val is not None and not stale:
        f = _frac(p_val, lo, hi)
        if f > 0:
            d.arc(box, ARC_START, ARC_START + ARC_SWEEP * f, fill=BLACK, width=th)
        # needle tip marker
        deg = ARC_START + ARC_SWEEP * f
        d.line([_polar(cx, cy, R - th - 4, deg), _polar(cx, cy, R + 2, deg)], fill=BLACK, width=3)
    elif p_val is not None:  # stale: hollow marker only
        deg = ARC_START + ARC_SWEEP * _frac(p_val, lo, hi)
        d.line([_polar(cx, cy, R - th, deg), _polar(cx, cy, R, deg)], fill=BLACK, width=2)
    # alert threshold ticks (outside the arc)
    if p_alert:
        for v in p_alert:
            if v is None:
                continue
            deg = ARC_START + ARC_SWEEP * _frac(v, lo, hi)
            d.line([_polar(cx, cy, R + 1, deg), _polar(cx, cy, R + 6, deg)], fill=BLACK, width=2)
        if hum_first and None not in p_alert:  # safe-zone bracket joining the two limits
            a0 = ARC_START + ARC_SWEEP * _frac(p_alert[0], lo, hi)
            a1 = ARC_START + ARC_SWEEP * _frac(p_alert[1], lo, hi)
            d.arc([cx - R - 6, cy - R - 6, cx + R + 6, cy + R + 6], a0, a1, fill=BLACK, width=2)
    # scale labels at the arc ends
    sf = font(10)
    lo_u, hi_u = (lo, hi) if hum_first else (to_units(lo, ctx.units), to_units(hi, ctx.units))
    lx, ly = _polar(cx, cy, R - th / 2, ARC_START)
    rx, ry = _polar(cx, cy, R - th / 2, ARC_START + ARC_SWEEP)
    center_text(d, lx, ly + 6, f"{lo_u:.0f}", sf)
    center_text(d, rx, ry + 6, f"{hi_u:.0f}", sf)

    # big number
    if hum_first:
        t, unit = ("—" if p_val is None else f"{p_val:.0f}"), "%RH"
    else:
        t, unit = fmt_temp(p_val, ctx.units), f"°{ctx.units.upper()}"
    tf = fit_font(d, t, int((R - th) * 1.45), int(R * (0.7 if hum_first else 0.6)), 12, bold=True)
    center_text(d, cx, cy - 2, t, tf, BLACK, "mm")
    deg_y = cy + tf.size * 0.5
    center_text(d, cx, deg_y, unit, font(max(9, int(R * 0.22))), BLACK, "mt")

    # 24 h range bars: dithered band = 24 h low..high, black tick = now, short ticks = alert limits.
    # Bar 1 = the primary quantity with its 24 h range as text; bar 2 = the other one with its current value.
    def fmt_range(rng, is_hum):
        if not rng:
            return "—"
        a, b = rng if is_hum else (to_units(v, ctx.units) for v in rng)
        return f"{a:.0f}–{b:.0f}" if max(abs(a), abs(b)) < 100 else f"{a:.0f}-{b:.0f}"
    bx0 = x + pad + 6
    right = x + w - pad - 6
    ty = int(cy + R * 0.5 + 18)  # below the arc ends and their scale labels
    ttxt = fmt_range(p_24h, hum_first)
    tf_small = font(11)
    hy = ty + 18
    if s_val is None:
        htxt = "—"
    elif hum_first:
        htxt = f"{to_units(s_val, ctx.units):.0f}°"
    else:
        htxt = f"{s_val:.0f}%"
    hf = font(13, True)
    label_w = max(text_w(d, ttxt, tf_small), text_w(d, htxt, hf))
    bar_w = int(right - label_w - 6 - bx0)
    range_bar(d, bx0, ty + 3, bar_w, 9, p_scale, p_24h, None if stale else p_val, p_alert)
    breached = bool(p_24h and p_alert and any(_outside(v, p_alert) for v in p_24h))
    if breached:  # went past an alert limit in the last 24 h, even if it's fine now
        tw = text_w(d, ttxt, tf_small)
        d.rectangle([right - tw - 3, ty + 1, right + 2, ty + 15], fill=BLACK)
        d.text((right, ty + 8), ttxt, font=tf_small, fill=WHITE, anchor="rm")
    else:
        d.text((right, ty + 8), ttxt, font=tf_small, fill=BLACK, anchor="rm")
    range_bar(d, bx0, hy + 3, bar_w, 9, s_scale, s_24h, None if stale else s_val, s_alert)
    d.text((right, hy + 8), htxt, font=hf, fill=BLACK, anchor="rm")
    if _outside(s_val, s_alert):
        hw = text_w(d, htxt, hf)
        d.rectangle([right - hw - 2, hy - 1, right + 2, hy + 16], outline=BLACK, width=2)

    # age / status row: "3m · 24h" (the second part is how much history the bars cover)
    ay = y + h - 14
    age = age_text(r.observed, now) if r.age_known else ""
    cov = ""
    if r.temp_24h or r.hum_24h:
        cov = "24h" if r.history_hours >= 23 else f"{max(1, int(r.history_hours))}h"
    af = font(11, stale)
    if stale:
        s2 = "STALE · " + age if r.observed else "NO DATA"
        sw = text_w(d, s2, af)
        d.rounded_rectangle([cx - sw / 2 - 6, ay - 8, cx + sw / 2 + 6, ay + 7], radius=6, fill=BLACK)
        center_text(d, cx, ay, s2, af, WHITE, "mm")
    else:
        center_text(d, cx, ay, " · ".join(p for p in (age, cov) if p), af, BLACK, "mm")


def dither(d, x0: int, y0: int, x1: int, y1: int) -> None:
    """50% checkerboard fill: reads as grey on a 1-bit panel."""
    d.point([(xx, yy) for yy in range(y0, y1 + 1) for xx in range(x0, x1 + 1) if (xx + yy) % 2 == 0], fill=BLACK)


def range_bar(d, x: int, y: int, w: int, h: int, scale, rng, now_v, alert) -> None:
    lo, hi = scale
    d.rectangle([x, y, x + w, y + h], outline=BLACK, width=1)
    if rng:
        a = x + int(w * _frac(min(rng), lo, hi))
        b = x + int(w * _frac(max(rng), lo, hi))
        dither(d, a, y + 1, max(a + 1, b), y + h - 1)
        d.line([a, y, a, y + h], fill=BLACK, width=1)
        d.line([max(a + 1, b), y, max(a + 1, b), y + h], fill=BLACK, width=1)
    if now_v is not None:
        t = x + int(w * _frac(now_v, lo, hi))
        d.rectangle([t - 1, y - 3, t + 1, y + h + 3], fill=BLACK)
    if alert:
        for v in alert:
            if v is None:
                continue
            t = x + int(w * _frac(v, lo, hi))
            d.line([t, y - 4, t, y - 1], fill=BLACK, width=2)
            d.line([t, y + h + 1, t, y + h + 4], fill=BLACK, width=2)


SECTION_H = 20


def _sections(sensors: list[SensorReading]) -> list[tuple[str, list[SensorReading]]]:
    """Consecutive runs of the same group (the provider already sorted them)."""
    out: list[tuple[str, list[SensorReading]]] = []
    for s in sensors:
        if out and out[-1][0] == s.group:
            out[-1][1].append(s)
        else:
            out.append((s.group, [s]))
    return out


def grouped_grid(counts: list[int], W: float, H: float, titled: int) -> tuple[int, float, float]:
    """One column count for every section: -> (cols, cell w, cell h) giving the largest gauges."""
    best = None
    for cols in range(1, max(counts) + 1):
        rows = sum(math.ceil(n / cols) for n in counts)
        cw, ch = W / cols, (H - titled * SECTION_H) / rows
        key = (gauge_radius(cw, ch), -sum(cols * math.ceil(n / cols) - n for n in counts))
        if best is None or key > best[0]:
            best = (key, (cols, cw, ch))
    return best[1]


def draw_section_title(d, x: int, y: int, w: int, name: str, items: list[SensorReading]) -> None:
    n_alarm = sum(1 for s in items if s.temp_out_of_range() or s.hum_out_of_range())
    f = font(13, True)
    label = name.upper()
    d.text((x + 4, y + SECTION_H / 2), label, font=f, fill=BLACK, anchor="lm")
    right = f"{len(items)}" + (f" · {n_alarm} ALERT" if n_alarm else "")
    rf = font(11, bool(n_alarm))
    rw = text_w(d, right, rf)
    d.text((x + w - 4, y + SECTION_H / 2), right, font=rf, fill=BLACK, anchor="rm")
    lx0, lx1 = x + 4 + text_w(d, label, f) + 8, x + w - 4 - rw - 8
    if lx1 > lx0:
        d.line([lx0, y + SECTION_H / 2, lx1, y + SECTION_H / 2], fill=BLACK, width=1)


def page_sensors(d, W, H, snap: Snapshot, ctx: Context) -> None:
    sensors = snap.sensors
    n_alarm = sum(1 for s in sensors if s.temp_out_of_range() or s.hum_out_of_range())
    sub = f"{len(sensors)} sensors" + (f" · {n_alarm} ALERT" if n_alarm else "")
    draw_header(d, W, ctx, sub, "sensors")
    top, bottom = HEADER_H + 4, H - FOOTER_H - 4
    if not sensors:
        center_text(d, W / 2, (top + bottom) / 2, "No SensorPush data yet", font(20, True), BLACK, "mm")
    elif not any(s.group for s in sensors):
        cols, rows = sensor_grid(len(sensors), W - 8, bottom - top)
        cw, ch = (W - 8) / cols, (bottom - top) / rows
        for i, s in enumerate(sensors):
            cx, cy = i % cols, i // cols
            draw_gauge(d, int(4 + cx * cw), int(top + cy * ch), int(cw), int(ch), s, ctx)
    else:
        secs = [(name or "Other", items) for name, items in _sections(sensors)]
        cols, cw, ch = grouped_grid([len(i) for _, i in secs], W - 8, bottom - top, len(secs))
        y = float(top)
        for name, items in secs:
            draw_section_title(d, 4, int(y), W - 8, name, items)
            y += SECTION_H
            for i, s in enumerate(items):
                cx, cy = i % cols, i // cols
                draw_gauge(d, int(4 + cx * cw), int(y + cy * ch), int(cw), int(ch), s, ctx)
            y += math.ceil(len(items) / cols) * ch
    draw_footer(d, W, H, ctx, "◀ ▶ pages" if ctx.page_count > 1 else "")


# --------------------------------------------------------------------- icons
def icon(d, kind: str, x: float, y: float, s: float, fg, active: Optional[bool]) -> None:
    """Simple line icons drawn from primitives, in an s×s box at (x, y)."""
    w = max(2, int(s / 12))
    cx, cy = x + s / 2, y + s / 2
    if kind == "light":
        r = s * 0.3
        d.ellipse([cx - r, y + s * 0.08, cx + r, y + s * 0.08 + 2 * r], outline=fg, width=w,
                  fill=fg if active else None)
        d.rectangle([cx - r * 0.5, y + s * 0.72, cx + r * 0.5, y + s * 0.8], fill=fg)
        d.rectangle([cx - r * 0.4, y + s * 0.84, cx + r * 0.4, y + s * 0.9], fill=fg)
    elif kind == "lock":
        bx0, by0, bx1, by1 = x + s * 0.2, y + s * 0.45, x + s * 0.8, y + s * 0.92
        d.rounded_rectangle([bx0, by0, bx1, by1], radius=int(s * 0.06), fill=fg)
        sr = s * 0.2
        shift = -s * 0.18 if active else 0  # unlocked: shackle swung up and open
        d.arc([cx - sr, y + s * 0.12 + shift, cx + sr, y + s * 0.12 + 2 * sr + shift], 180, 360, fill=fg, width=w + 1)
        d.line([cx + sr, y + s * 0.12 + sr + shift, cx + sr, by0], fill=fg, width=w + 1)
        if not active:
            d.line([cx - sr, y + s * 0.12 + sr, cx - sr, by0], fill=fg, width=w + 1)
    elif kind == "thermostat":
        r = s * 0.4
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=w)
        d.arc([cx - r * 0.7, cy - r * 0.7, cx + r * 0.7, cy + r * 0.7], 135, 405, fill=fg, width=w)
        d.line([cx, cy, *_polar(cx, cy, r * 0.6, 300)], fill=fg, width=w)
    elif kind == "cover":
        d.polygon([(x + s * 0.1, y + s * 0.4), (cx, y + s * 0.1), (x + s * 0.9, y + s * 0.4)], outline=fg, width=w)
        d.rectangle([x + s * 0.18, y + s * 0.4, x + s * 0.82, y + s * 0.9], outline=fg, width=w)
        n = 1 if active else 4
        for i in range(n):
            yy = y + s * (0.5 + i * 0.1)
            d.line([x + s * 0.24, yy, x + s * 0.76, yy], fill=fg, width=w)
    elif kind == "contact":
        d.rectangle([x + s * 0.25, y + s * 0.1, x + s * 0.75, y + s * 0.9], outline=fg, width=w)
        if active:
            d.polygon([(x + s * 0.25, y + s * 0.1), (x + s * 0.55, y + s * 0.2), (x + s * 0.55, y + s * 0.98),
                       (x + s * 0.25, y + s * 0.9)], fill=fg)
        else:
            d.ellipse([x + s * 0.6, cy - s * 0.04, x + s * 0.68, cy + s * 0.04], fill=fg)
    elif kind == "fan":
        for k in range(3):
            a = math.radians(k * 120 - 90)
            ex, ey = cx + math.cos(a) * s * 0.22, cy + math.sin(a) * s * 0.22
            d.ellipse([ex - s * 0.16, ey - s * 0.16, ex + s * 0.16, ey + s * 0.16],
                      outline=fg, width=w, fill=fg if active else None)
        d.ellipse([cx - s * 0.07, cy - s * 0.07, cx + s * 0.07, cy + s * 0.07], fill=fg)
    elif kind in ("switch", "outlet"):
        d.rounded_rectangle([x + s * 0.2, y + s * 0.1, x + s * 0.8, y + s * 0.9], radius=int(s * 0.1), outline=fg,
                            width=w)
        ky = y + s * (0.22 if active else 0.5)
        d.rounded_rectangle([x + s * 0.32, ky, x + s * 0.68, ky + s * 0.28], radius=int(s * 0.05), fill=fg)
    elif kind == "scene":
        pts = []
        for k in range(8):
            rr = s * (0.45 if k % 2 == 0 else 0.15)
            a = math.radians(k * 45 - 90)
            pts.append((cx + math.cos(a) * rr, cy + math.sin(a) * rr))
        d.polygon(pts, fill=fg)
    else:
        r = s * 0.35
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=w)
        d.ellipse([cx - r / 3, cy - r / 3, cx + r / 3, cy + r / 3], fill=fg)


def draw_tile(d, x, y, w, h, dev: Device, selected: bool) -> None:
    inv = bool(dev.active)
    fg, bg = (WHITE, BLACK) if inv else (BLACK, WHITE)
    m = 7
    box = [x + m, y + m, x + w - m, y + h - m]
    if selected:  # thick outer ring with a white gap, visible on both normal and inverted tiles
        d.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=14, outline=BLACK, width=5)
    d.rounded_rectangle(box, radius=10, fill=bg, outline=BLACK, width=2)
    if not dev.available:
        for k in range(int(box[0]) - h, int(box[2]), 9):  # light hatching for unavailable
            d.line([max(k, box[0] + 3), box[1] + 3 + max(0, box[0] - k), min(k + h, box[2] - 3),
                    box[1] + 3 + min(h, box[2] - k) - 6], fill=BLACK, width=1)
    s = min(w, h) * 0.32
    icon(d, dev.kind, x + m + 10, y + m + 10, s, fg, dev.active)
    if dev.controllable:  # small corner mark: this tile can be toggled with Confirm
        d.polygon([(box[2] - 18, box[1] + 2), (box[2] - 2, box[1] + 2), (box[2] - 2, box[1] + 18)], fill=fg)
    inner_w = int(w - 2 * m - 20)
    sf = fit_font(d, dev.state, inner_w, int(h * 0.2), 12, bold=True)
    d.text((x + m + 10, y + h - m - 44), dev.state, font=sf, fill=fg, anchor="ls")
    nf = fit_font(d, dev.name, inner_w, 15, 10, bold=True)
    d.text((x + m + 10, y + h - m - 24), ellipsize(d, dev.name, nf, inner_w), font=nf, fill=fg, anchor="ls")
    sub = " · ".join(p for p in (dev.room, dev.detail) if p)
    if sub:
        f = font(11)
        d.text((x + m + 10, y + h - m - 9), ellipsize(d, sub, f, inner_w), font=f, fill=fg, anchor="ls")


def page_home(d, W, H, snap: Snapshot, ctx: Context) -> None:
    devs = snap.devices
    on = sum(1 for x in devs if x.active)
    draw_header(d, W, ctx, f"{len(devs)} devices · {on} active", "home")
    top, bottom = HEADER_H + 4, H - FOOTER_H - 4
    if not devs:
        center_text(d, W / 2, (top + bottom) / 2, "No devices configured", font(20, True), BLACK, "mm")
    else:
        cols, rows = best_grid(len(devs), W - 8, bottom - top, target_aspect=1.0)
        cw, ch = (W - 8) / cols, (bottom - top) / rows
        for i, dv in enumerate(devs):
            draw_tile(d, int(4 + (i % cols) * cw), int(top + (i // cols) * ch), int(cw), int(ch), dv,
                      i == ctx.selection)
    hint = "▲▼ select · OK toggle" if any(x.controllable for x in devs) else ("◀ ▶ pages" if ctx.page_count > 1 else "")
    draw_footer(d, W, H, ctx, hint)


def page_scenes(d, W, H, snap: Snapshot, ctx: Context) -> None:
    scenes = snap.scenes
    draw_header(d, W, ctx, f"{len(scenes)} scenes", "scenes")
    top, bottom = HEADER_H + 8, H - FOOTER_H - 8
    if not scenes:
        center_text(d, W / 2, (top + bottom) / 2, "No scenes configured", font(20, True), BLACK, "mm")
    else:
        cols = 1 if W < H else 2
        rows = math.ceil(len(scenes) / cols)
        cw = (W - 16) / cols
        rh = min(96, (bottom - top) / rows)
        for i, sc in enumerate(scenes):
            x = 8 + (i % cols) * cw
            y = top + (i // cols) * rh
            sel = i == ctx.selection
            box = [x + 4, y + 4, x + cw - 4, y + rh - 4]
            fg = WHITE if sel else BLACK
            d.rounded_rectangle(box, radius=14, fill=BLACK if sel else WHITE, outline=BLACK, width=2)
            s = rh * 0.42
            icon(d, "scene", box[0] + 14, (box[1] + box[3]) / 2 - s / 2, s, fg, None)
            f = fit_font(d, sc.name, int(cw - s - 60), int(min(30, rh * 0.36)), 12, bold=True)
            d.text((box[0] + s + 30, (box[1] + box[3]) / 2), ellipsize(d, sc.name, f, int(cw - s - 60)), font=f,
                   fill=fg, anchor="lm")
            if not sc.available:
                d.text((box[2] - 12, (box[1] + box[3]) / 2), "not set up", font=font(11), fill=fg, anchor="rm")
            elif sel:
                d.text((box[2] - 14, (box[1] + box[3]) / 2), "OK ▶", font=font(14, True), fill=fg, anchor="rm")
    draw_footer(d, W, H, ctx, "▲▼ select · OK run")


def page_calibrate(d, W, H, snap: Snapshot, ctx: Context) -> None:
    """Edge rulers for finding how much of the logical page the bezel hides (display.margins).

    Each edge has a tick every 2 px (long every 10 px) and labels 10, 20, 30, 40 at that distance
    from the edge. The smallest number you can read fully on an edge is roughly the margin it needs.
    """
    d.rectangle([0, 0, W - 1, H - 1], outline=BLACK, width=1)
    f = font(11, True)
    for dist in range(0, 52, 2):
        L = 12 if dist % 10 == 0 else 5
        d.line([dist, H / 2 - 120, dist, H / 2 - 120 + L], fill=BLACK)          # left
        d.line([W - 1 - dist, H / 2 - 120, W - 1 - dist, H / 2 - 120 + L], fill=BLACK)  # right
        d.line([W / 2 - 100, dist, W / 2 - 100 + L, dist], fill=BLACK)            # top
        d.line([W / 2 - 100, H - 1 - dist, W / 2 - 100 + L, H - 1 - dist], fill=BLACK)  # bottom
    for dist in (10, 20, 30, 40):
        d.text((dist, H / 2 - 60 + dist * 2), str(dist), font=f, fill=BLACK, anchor="lm")       # left edge
        d.text((W - 1 - dist, H / 2 - 60 + dist * 2), str(dist), font=f, fill=BLACK, anchor="rm")  # right
        d.text((W / 2 - 60 + dist * 3, dist), str(dist), font=f, fill=BLACK, anchor="mt")      # top
        d.text((W / 2 - 60 + dist * 3, H - 1 - dist), str(dist), font=f, fill=BLACK, anchor="mb")  # bottom
    lines = ["CALIBRATION", "", "On each edge, which numbers", "(10 20 30 40) are cut off?",
             "", "LEFT · RIGHT · TOP · BOTTOM", "", f"logical {W}×{H}"]
    for i, t in enumerate(lines):
        center_text(d, W / 2, H / 2 + 60 + i * 22, t, font(16, i == 0), BLACK, "mm")


PAGES = {"sensors": page_sensors, "home": page_home, "scenes": page_scenes, "calibrate": page_calibrate}


def selectable_count(page: str, snap: Snapshot) -> int:
    if page == "scenes":
        return len(snap.scenes)
    if page == "home":
        return len(snap.devices) if any(d.controllable for d in snap.devices) else 0
    return 0


def logical_size(orientation: str, native_w: int = 800, native_h: int = 480) -> tuple[int, int]:
    return (native_h, native_w) if orientation.startswith("portrait") else (native_w, native_h)


def render_size(page: str, snap: Snapshot, ctx: Context, W: int, H: int,
                margins=(0, 0, 0, 0)) -> Image.Image:
    """Draw a page at W×H. margins (top, right, bottom, left) shrink the drawn area for bezels."""
    top, right, bottom, left = (max(0, int(m)) for m in margins) if page != "calibrate" else (0, 0, 0, 0)
    img = Image.new("1", (W, H), WHITE)
    inner = Image.new("1", (W - left - right, H - top - bottom), WHITE)
    d = ImageDraw.Draw(inner)
    d.fontmode = "1"  # no anti-aliasing: crisp 1-bit glyphs
    PAGES[page](d, inner.width, inner.height, snap, ctx)
    img.paste(inner, (left, top))
    return img


def to_native(img: Image.Image, orientation: str) -> Image.Image:
    t = ORIENTATIONS.get(orientation)
    return img.transpose(t) if t is not None else img


def pack_1bpp(img: Image.Image) -> bytes:
    """MSB-first rows, 1 = white — the layout FreeInkDisplay's framebuffer uses."""
    assert img.mode == "1" and img.width % 8 == 0
    return img.tobytes()
