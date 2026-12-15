"""Solidus signal chart: the red and black twin of vip_signal_chart.py (v3, 15 Dec 2026: made to read on a phone).

Black 2000x1250 canvas with one large faint SOLIDUS behind the candles. Header: the pair large on the left
with a SELL LIMIT or BUY LIMIT pill and the timeframe, the wordmark and channel link on the right. White up
candles, red down candles, hairline price grid with the prices on the left and UTC times along the bottom. A
grey stop zone and a red target zone; the entry line runs on across the candles as dots. One row per level
right of the zone: a filled tag (TP, ENTRY, SL), the price in large bold digits and the R, pushed apart when
levels crowd (a thin elbow joins a moved row to its line). The
timeframe and the candle window follow vip_signal_chart's pick_tf / signal_window rules (copied here so the
3m chart is allowed too).

Public entry:  async render_signal_png(sig, *, bars=None) -> bytes | None   (never raises)
  bars: {tf: [[time, open, high, low, close, ...], ...]} oldest first; None fetches closed candles from
  TradingView with tv_candles.fetch_bars(OANDA:XAUUSD). The drawing runs in asyncio.to_thread on an explicit
  Figure and Agg canvas with explicit colours and font properties: it never calls matplotlib.use(), pyplot or
  rc_context and never changes rcParams, so it cannot disturb the Exposed VIP chart (review S6); dashes are plain segments,
  so lines.scale_dashes does not matter. Solidus renders still run one at a time behind a module lock.
  matplotlib and Pillow load on first use only, so importing this module never fails where they are missing
  (the chart is then None).
Sync helper for tests and previews:  render(sig, bars, tf=None) -> {"png", "tf", "bars", "ylim", "labels"}
  where "labels" lists each label's text and pixel box (x0, y0, x1, y1), bottom-left origin.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import math
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import cards, theme
from .types import Signal

log = logging.getLogger("solidus")

WIDTH, HEIGHT, DPI = 2000, 1250, 100
TF_NAMES = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "60": "1h", "240": "4h"}
FETCH_TFS = ("1", "3", "5", "15", "60")
FETCH_SYMBOL = "OANDA:XAUUSD"  # tv_candles keeps an exchange prefix as given
FETCH_TIMEOUT = 12.0
RENDER_TIMEOUT = 15.0
TARGET_RATIO = 4.0  # trade box (stop to last TP) about 4 typical candles tall
MIN_BARS = 30
LABEL_GAP = 74  # row height in pixels plus a little air
HEADER_BOTTOM = 190  # the header sits above this
AXES_BOTTOM = 96  # room for the times
AXES_LEFT = 150  # room for the grid prices
AXES_RIGHT_PAD = 50
HEAD_Y = 92  # header centre line
EDGE = 60  # header and grid inset
LABEL_COLUMN = 552  # pixels right of the trade zone for the level rows
LABEL_INSET = 34  # gap between the zone end and the rows
TAG_W, TAG_H = 136, 56
DASH_ON, DASH_OFF = 4.0, 12.0  # the entry line across the candles, pixels
UP = "#F2F2F2"
DOWN = "#D3120C"  # down candles: a step below the accent red
AXIS_INK = "#77777E"  # grid prices and times
GRID_INK = "#1B1B1F"
STOP_TAG = "#3A3A40"

Bars = Mapping[str, Sequence[Sequence[float]]]
_LOCK = threading.Lock()  # one Solidus render at a time (memory and CPU, not settings)


# ---- levels and text ---------------------------------------------------------------------------------------


def places(symbol: str) -> int:
    """Gold is posted with 3 decimals (as the engine writes it); anything else with 2."""
    return 3 if "XAU" in str(symbol).upper() else 2


def price(symbol: str, value: float) -> str:
    return f"{float(value):,.{places(symbol)}f}"


def rr_label(rr: float) -> str:
    text = f"{float(rr):.2f}".rstrip("0").rstrip(".")
    return text + "R"


def labels_for(sig: Signal) -> List[Tuple[str, float, str]]:
    """(text, level, colour) for the entry, the stop and every target."""
    sym = sig.symbol
    out = [(f"{sig.side.upper()} LIMIT  {price(sym, sig.entry)}", sig.entry, theme.INK)]
    out.append((f"SL  {price(sym, sig.sl)}", sig.sl, theme.MUTED))
    for i, (target, rr) in enumerate(zip((sig.tp1, sig.tp2, sig.tp3), sig.tp_rr), 1):
        out.append((f"TP{i}  {price(sym, target)}  {rr_label(rr)}", target, theme.INK))
    return out


def title_for(sig: Signal, tf: str) -> str:
    side = "Sell" if sig.side.upper().startswith("S") else "Buy"
    return f"{sig.symbol.upper().split(':')[-1]} {TF_NAMES.get(tf, tf + 'm')}  ·  {side} limit"


# ---- timeframe and window (vip_signal_chart rules) ---------------------------------------------------------


def _rows(bars_by_tf: Bars, tf: str) -> List[List[float]]:
    return [[float(v) for v in row[:5]] for row in bars_by_tf[tf]]


def usable(bars_by_tf: Bars) -> List[str]:
    return [tf for tf in TF_NAMES if tf in bars_by_tf and len(bars_by_tf[tf] or []) >= 5]


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def pick_tf(bars_by_tf: Bars, box_lo: float, box_hi: float) -> str:
    """The box should be about TARGET_RATIO typical candles tall; the last 30 candles plus the box should span
    at most 3 box heights. Timeframes passing the second rule win; the closest to the first is used.
    """
    h = float(box_hi) - float(box_lo)
    if h <= 0:
        raise ValueError("the trade box has no height")
    tfs = usable(bars_by_tf)
    full = [tf for tf in tfs if len(bars_by_tf[tf]) >= MIN_BARS]
    scored: List[Tuple[bool, float, str]] = []
    for tf in full or tfs:
        a = _rows(bars_by_tf, tf)[-60:]
        candle = _median([r[2] - r[3] for r in a])
        if candle <= 0:
            continue
        recent = a[-30:]
        span = max(max(r[2] for r in recent), box_hi) - min(min(r[3] for r in recent), box_lo)
        scored.append((span > 3.0 * h, abs(math.log(h / candle / TARGET_RATIO)), tf))
    if not scored:
        raise ValueError("no timeframe has enough usable candles")
    return min(scored)[2]


def signal_window(
    allbars: List[List[float]], box_lo: float, box_hi: float
) -> Tuple[List[List[float]], float, float]:
    """Price window: the box plus 0.6x its height each side (stretched to the current price); show the recent
    candles inside it (24 to 80)."""
    h = box_hi - box_lo
    now = allbars[-1][4]
    win_lo = min(box_lo - 0.6 * h, now - 0.15 * h)
    win_hi = max(box_hi + 0.6 * h, now + 0.15 * h)
    slack = 0.4 * h
    n = 0
    for row in allbars[::-1][:80]:
        if row[3] < win_lo - slack or row[2] > win_hi + slack:
            break
        n += 1
    n = min(max(n, 24), len(allbars))
    return allbars[-n:], win_lo, win_hi


def fit_ylim(bars: List[List[float]], win_lo: float, win_hi: float, h: float) -> Tuple[float, float]:
    lo, hi = min(min(r[3] for r in bars), win_lo), max(max(r[2] for r in bars), win_hi)
    lo, hi = max(lo, win_lo - 1.2 * h), min(hi, win_hi + 1.2 * h)
    pad = 0.06 * (hi - lo)
    return lo - pad, hi + pad


def spread(want: Sequence[float], gap: float, bottom: float, top: float) -> List[float]:
    """Label centres (pixels, price order) pushed apart to at least `gap`, then kept inside [bottom, top]."""
    ys = list(want)
    for _ in range(200):
        moved = False
        for i in range(1, len(ys)):
            d = ys[i] - ys[i - 1]
            if d < gap - 0.5:
                push = (gap - d) / 2
                ys[i - 1] -= push
                ys[i] += push
                moved = True
        if not moved:
            break
    if ys:
        shift = max(0.0, ys[-1] - top) - max(0.0, bottom - ys[0])
        ys = [y - shift for y in ys]
    return ys


# ---- drawing -----------------------------------------------------------------------------------------------


def _pt(pixels: float) -> float:
    return pixels * 72 / DPI


def _dashes(x0: float, x1: float, px_per_x: float, on: float = DASH_ON, off: float = DASH_OFF) -> List[float]:
    """Start and end x of each dash between x0 and x1 (data units; on and off in pixels). Dashes are drawn
    as plain segments so no matplotlib setting (lines.scale_dashes) is read or changed.
    """
    out: List[float] = []
    step_on, step = on / px_per_x, (on + off) / px_per_x
    x = x0
    while x < x1:
        out += [x, min(x + step_on, x1)]
        x += step
    return out


def _header(image: Any, sig: Signal, title: str) -> None:
    """Pair, side pill and timeframe on the left; wordmark over the channel link on the right."""
    from PIL import ImageDraw

    draw = ImageDraw.Draw(image)
    pair, _, timeframe = title.split("  \u00b7  ")[0].partition(" ")
    x = EDGE + cards.draw_text(image, (EDGE, HEAD_Y), pair, size=68, bold=True, anchor="lm") + 34
    side = f"{sig.side.upper()} LIMIT"
    width = cards.text_width(side, 34, True) + 52
    draw.rounded_rectangle((x, HEAD_Y - 33, x + width, HEAD_Y + 33), 12, fill=theme.RED)
    cards.draw_text(image, (x + width / 2, HEAD_Y), side, size=34, bold=True, fill="#FFFFFF", anchor="mm")
    cards.draw_text(
        image, (x + width + 30, HEAD_Y), timeframe, size=38, fill=theme.MUTED, anchor="lm", max_width=200
    )
    right = WIDTH - EDGE
    cards.draw_text(image, (right, HEAD_Y - 22), theme.BRAND_SHORT, size=40, bold=True, anchor="rm")
    cards.draw_text(
        image, (right, HEAD_Y + 24), cards.HANDLE, size=28, bold=True, fill=theme.RED, anchor="rm"
    )


def _draw(sig: Signal, bars: List[List[float]], title: str, ylim: Tuple[float, float]) -> Dict[str, Any]:
    """Draw on an explicit Figure and Agg canvas with explicit colours, widths and font properties: no
    pyplot, no matplotlib.use(), no rc_context, no rcParams changes (review S6). Pillow adds the text."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import to_rgba
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle
    from matplotlib.ticker import MaxNLocator
    from PIL import Image, ImageDraw

    entry, sl = float(sig.entry), float(sig.sl)
    tps = [float(sig.tp1), float(sig.tp2), float(sig.tp3)]
    far = max(tps, key=lambda t: abs(t - entry))
    n = len(bars)
    box_left = n + 0.2
    zone_end = box_left + max(5.0, 0.2 * n)
    ax_x0, ax_x1 = AXES_LEFT, WIDTH - AXES_RIGHT_PAD
    ax_w = ax_x1 - ax_x0
    share = LABEL_COLUMN / ax_w  # the right-hand row column, as a share of the axes width
    right = (zone_end + share) / (1 - share)  # x limit that leaves the column after zone_end
    lo, hi = ylim
    axis_places = 2 if abs(entry) >= 10 else 5

    fig = Figure(figsize=(WIDTH / DPI, HEIGHT / DPI), dpi=DPI)
    fig.patch.set_alpha(0.0)  # drawn over the canvas that already holds the watermark
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_axes(
        (ax_x0 / WIDTH, AXES_BOTTOM / HEIGHT, ax_w / WIDTH, (HEIGHT - AXES_BOTTOM - HEADER_BOTTOM) / HEIGHT)
    )
    ax.set_axis_off()
    ax.set_xlim(-1, right)
    ax.set_ylim(lo, hi)
    px_per_x = ax_w / (right + 1)
    to_px = ax.transData.transform

    grid = [g for g in MaxNLocator(nbins=6).tick_values(lo, hi) if lo < g < hi]
    ax.hlines(grid, -1, zone_end, color=GRID_INK, linewidth=_pt(2), zorder=1)
    for a, b, colour, fill in ((entry, sl, "#A0A0A8", 0.20), (far, entry, theme.RED, 0.22)):
        ax.add_patch(
            Rectangle(
                (box_left, min(a, b)),
                zone_end - box_left,
                abs(b - a),
                facecolor=to_rgba(colour, fill),
                edgecolor="none",
                linewidth=0,
                zorder=2,
            )
        )

    body_w = 0.66
    wick = _pt(min(5.0, max(2.0, 0.12 * px_per_x)))
    thin = (hi - lo) * 3 / (HEIGHT - AXES_BOTTOM - HEADER_BOTTOM)  # a doji still shows as a 3 px body
    for i, (_, open_, high, low, close) in enumerate(bars):
        colour = UP if close >= open_ else DOWN
        ax.vlines(i, low, high, color=colour, linewidth=wick, zorder=3)
        height = max(abs(close - open_), thin)
        ax.add_patch(
            Rectangle(
                (i - body_w / 2, (open_ + close - height) / 2),
                body_w,
                height,
                facecolor=colour,
                edgecolor="none",
                linewidth=0,
                zorder=4,
            )
        )

    xs = _dashes(-1, box_left, px_per_x)
    ax.hlines([entry] * (len(xs) // 2), xs[0::2], xs[1::2], color="#8E8E95", linewidth=_pt(2.5), zorder=2.5)
    ax.hlines(entry, box_left, zone_end, color=theme.INK, linewidth=_pt(4), zorder=6)
    ax.hlines(sl, box_left, zone_end, color="#A0A0A8", linewidth=_pt(3), zorder=5)
    ax.hlines(tps, box_left, zone_end, color=theme.RED, linewidth=_pt(3), zorder=5)

    labels = labels_for(sig)
    canvas.draw()
    want = [float(to_px((zone_end, level))[1]) for _, level, _ in labels]
    order = sorted(range(len(labels)), key=lambda k: (labels[k][1], k))
    bottom_px = float(ax.transAxes.transform((0, 0))[1]) + LABEL_GAP / 2
    top_px = float(ax.transAxes.transform((0, 1))[1]) - LABEL_GAP / 2
    placed = dict(zip(order, spread([want[k] for k in order], LABEL_GAP, bottom_px, top_px)))
    end_px = float(to_px((zone_end, 0))[0])
    grid_px = [(g, HEIGHT - float(to_px((0, g))[1])) for g in grid]
    times_px = [(bars[i][0], float(to_px((i, lo))[0])) for i in range(n // 8, n, max(1, n // 4))]

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=DPI, transparent=True)
    buffer.seek(0)
    image = cards.new_canvas(WIDTH, HEIGHT).convert("RGBA")
    with Image.open(buffer) as saved:
        image.alpha_composite(saved.convert("RGBA"))
    image = image.convert("RGB")
    draw = ImageDraw.Draw(image)

    for value, y in grid_px:
        text = f"{value:,.{axis_places}f}"
        cards.draw_text(image, (AXES_LEFT - 14, y), text, size=24, fill=AXIS_INK, anchor="rm")
    for stamp, x in times_px:
        text = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime("%H:%M")
        cards.draw_text(image, (x, HEIGHT - 52), text, size=24, fill=AXIS_INK, anchor="mm")

    cards.draw_text(image, (AXES_LEFT - 14, HEIGHT - 52), "UTC", size=24, fill=AXIS_INK, anchor="rm")

    row_x = end_px + LABEL_INSET
    tags = ["ENTRY", "SL", "TP1", "TP2", "TP3"]
    notes = ["", "-1R"] + ["+" + rr_label(rr) for rr in sig.tp_rr]
    boxes_px = []
    for k in order:
        text, level, _ = labels[k]
        y, line_y = HEIGHT - placed[k], HEIGHT - want[k]
        line = theme.INK if k == 0 else ("#A0A0A8" if k == 1 else theme.RED)
        mid = end_px + LABEL_INSET * 0.5
        draw.line([(end_px, line_y), (mid, line_y), (mid, y), (row_x, y)], fill=line, width=3)
        fill = theme.INK if k == 0 else (STOP_TAG if k == 1 else theme.RED)
        ink = theme.BG if k == 0 else "#FFFFFF"
        draw.rounded_rectangle((row_x, y - TAG_H / 2, row_x + TAG_W, y + TAG_H / 2), 10, fill=fill)
        cards.draw_text(image, (row_x + TAG_W / 2, y), tags[k], size=29, bold=True, fill=ink, anchor="mm")
        x = row_x + TAG_W + 20
        digits = theme.MUTED if k == 1 else theme.INK
        x += cards.draw_text(
            image,
            (x, y),
            price(sig.symbol, level),
            size=42,
            bold=True,
            fill=digits,
            anchor="lm",
            max_width=230,
        )
        if notes[k]:
            room = int(ax_x1 - x - 18)
            x += 18 + cards.draw_text(
                image, (x + 18, y), notes[k], size=31, fill=theme.MUTED, anchor="lm", max_width=room
            )
        box = (row_x, placed[k] - TAG_H / 2, x, placed[k] + TAG_H / 2)
        boxes_px.append({"text": text, "box": box})
    _header(image, sig, title)
    return {"png": cards.to_png(image), "labels": boxes_px}


def render(sig: Signal, bars_by_tf: Bars, tf: Optional[str] = None) -> Dict[str, Any]:
    """Draw the chart synchronously. Raises on bad input; render_signal_png is the safe wrapper."""
    levels = [float(sig.sl), float(sig.entry), float(sig.tp1), float(sig.tp2), float(sig.tp3)]
    box_lo, box_hi = min(levels), max(levels)
    tf = tf or pick_tf(bars_by_tf, box_lo, box_hi)
    allbars = _rows(bars_by_tf, tf)
    if len(allbars) < 5:
        raise ValueError(f"not enough candles on {tf}")
    bars, win_lo, win_hi = signal_window(allbars, box_lo, box_hi)
    ylim = fit_ylim(bars, win_lo, win_hi, box_hi - box_lo)
    with _LOCK:
        drawn = _draw(sig, bars, title_for(sig, tf), ylim)
    return {"png": drawn["png"], "tf": tf, "bars": len(bars), "ylim": ylim, "labels": drawn["labels"]}


async def _fetch() -> Dict[str, Any]:
    from .. import tv_candles

    return await asyncio.wait_for(tv_candles.fetch_bars(FETCH_SYMBOL, FETCH_TFS), FETCH_TIMEOUT)


async def render_signal_png(sig: Signal, *, bars: Optional[Bars] = None) -> Optional[bytes]:
    """The signal chart as PNG bytes, or None on any failure (no candles, timeout, matplotlib missing)."""
    try:
        if bars is None:
            bars = await _fetch()
        if not bars or not usable(bars):
            log.warning("[SOLIDUS CHART] ref=%s no usable candles, chart skipped", getattr(sig, "ref", "?"))
            return None
        result = await asyncio.wait_for(asyncio.to_thread(render, sig, bars), RENDER_TIMEOUT)
        return result["png"]
    except Exception as exc:
        log.warning("[SOLIDUS CHART] ref=%s failed %s: %s", getattr(sig, "ref", "?"), type(exc).__name__, exc)
        return None
