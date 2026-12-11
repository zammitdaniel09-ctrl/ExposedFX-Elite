"""Clean Exposed signal chart for the SamGtrades relay (owner request 11 Dec 2026).

White chart, blue/navy candles, the Exposed logo on top, only the order box with SL / entry / TP labels.
Ported from the trading skill's signal_chart.py (render_signal only: pick_tf, tf_rows, signal_window, fit_ylim,
draw_chart with the label de-collision block and rr_labels, black_logo, price formatting). Differences:
the fonts are matplotlib's bundled DejaVu Sans (Railway runs Linux, no Segoe UI), the logo is read from
telegram_worker/assets, the figure is drawn without pyplot and the result is returned as PNG bytes, and the
order label follows the signal (LIMIT, STOP or NOW).

Nothing here touches the network; the only files read are the logo and the fonts.
"""

from __future__ import annotations

import io
import threading
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")

import numpy as np  # noqa: E402
from matplotlib import rc_context  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.colors import to_rgba  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.font_manager import FontProperties  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402
from matplotlib.ticker import FuncFormatter, MaxNLocator  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

WIDTH, HEIGHT, DPI = 2000, 1250, 100
LOGO = Path(__file__).resolve().parent / "assets" / "exposed_trading_logo.png"
FONT_DIR = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
REGULAR = str(FONT_DIR / "DejaVuSans.ttf")
BOLD = str(FONT_DIR / "DejaVuSans-Bold.ttf")
BLUE, NAVY, CHARCOAL = "#2962FF", "#0D1B3E", "#2B2F36"
TF_NAMES = {"1": "1M", "5": "5M", "15": "15M", "60": "1H", "240": "4H"}
TARGET_RATIO = 4.0  # trade box (stop to last TP) about 4 typical candles tall
MIN_BARS = 30  # a timeframe needs this many candles to be judged
# (min, max) decimals per symbol. Gold allows 3 so the chart shows SamGtrades' levels as posted (4183.955).
DECIMALS = {
    "XAUUSD": (0, 3),
    "NAS100": (0, 2),
    "EURUSD": (5, 6),
    "GBPUSD": (5, 6),
    "XAGUSD": (2, 3),
    "USDJPY": (2, 3),
    "USOUSD": (2, 3),
}
ORDER_NAMES = {"LIMIT": "limit", "STOP": "stop", "NOW": "now"}

Bars = Mapping[str, Sequence[Sequence[float]]]
_LOCK = threading.Lock()  # matplotlib's rc settings are process-wide: one chart at a time


def short(symbol: str) -> str:
    return str(symbol).upper().replace("/", "").split(":")[-1]


def decimals(symbol: str) -> int:
    """Price decimals on the axis: two for most symbols, the symbol's minimum for five-digit FX."""
    low = DECIMALS.get(short(symbol), (0, 2))[0]
    return low if low >= 3 else 2


def price(symbol: str, value: float) -> str:
    """A level as the signal wrote it: at least the axis decimals, more when the price itself has them,
    never more than the symbol allows."""
    text = repr(float(value))
    own = len(text.split(".")[1].rstrip("0")) if "." in text and "e" not in text else 0
    places = min(max(decimals(symbol), own), DECIMALS.get(short(symbol), (0, 2))[1])
    return f"{float(value):,.{places}f}"


def points(pixels: float) -> float:
    """Matplotlib measures stroke widths and annotation offsets in points."""
    return pixels * 72 / DPI


def tf_rows(bars_by_tf: Bars, tf: str) -> np.ndarray:
    return np.asarray([row[:5] for row in bars_by_tf[tf]], dtype=float)  # rows may carry volume


def usable(bars_by_tf: Bars) -> List[str]:
    return [tf for tf in TF_NAMES if tf in bars_by_tf and len(bars_by_tf[tf]) >= 5]


def pick_tf(bars_by_tf: Bars, box_lo: float, box_hi: float) -> str:
    """Choose the timeframe from the trade's own size.

    1. The box (stop to last TP) should be about TARGET_RATIO typical candles tall on that timeframe.
    2. The last 30 candles plus the box should span at most 3 box heights, so the box stays big.
    Timeframes that pass rule 2 win; among them the closest to rule 1 is used.
    """
    h = float(box_hi) - float(box_lo)
    if h <= 0:
        raise ValueError("the trade box has no height")
    scored: List[Tuple[bool, float, str]] = []
    tfs = usable(bars_by_tf)
    full = [tf for tf in tfs if len(bars_by_tf[tf]) >= MIN_BARS]  # short histories count only when alone
    for tf in full or tfs:
        a = np.asarray([row[:5] for row in list(bars_by_tf[tf])[-60:]], dtype=float)
        candle = float(np.median(a[:, 2] - a[:, 3]))
        if candle <= 0:
            continue
        recent = a[-30:]
        span = max(float(recent[:, 2].max()), box_hi) - min(float(recent[:, 3].min()), box_lo)
        fits = span <= 3.0 * h
        scored.append((not fits, abs(float(np.log(h / candle / TARGET_RATIO))), tf))
    if not scored:
        raise ValueError("no timeframe has enough usable candles")
    return min(scored)[2]


def black_logo(source: Image.Image, width: int, opacity: float = 1.0) -> Image.Image:
    """The white RGBA wordmark recoloured black, keeping its alpha coverage."""
    height = round(source.height * width / source.width)
    alpha = source.getchannel("A").resize((width, height), Image.Resampling.LANCZOS)
    if opacity != 1.0:
        alpha = alpha.point(lambda value: round(value * opacity))
    result = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    result.putalpha(alpha)
    return result


def _font(path: str, size: float, bold: bool = False) -> FontProperties:
    if Path(path).exists():
        return FontProperties(fname=path, size=size)
    return FontProperties(family="DejaVu Sans", weight="bold" if bold else "normal", size=size)


def _pil_font(path: str, size: int) -> Any:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def rr_text(entry: float, sl: float, target: float) -> str:
    rr = abs(target - entry) / abs(entry - sl)
    return f"{rr:.0f}R" if abs(rr - round(rr)) < 0.05 else f"{rr:.2f}".rstrip("0").rstrip(".") + "R"


def _labels(
    symbol: str,
    side: str,
    order: str,
    entry: float,
    sl: float,
    tps: Sequence[float],
    rr_labels: Optional[Sequence[Optional[str]]],
) -> List[Tuple[str, float, str]]:
    """(text, level, colour) for the entry, the stop and every target."""
    out = [(f"{side.upper()} {order.upper()}  {price(symbol, entry)}", entry, "black")]
    out.append((f"SL  {price(symbol, sl)}", sl, CHARCOAL))
    for i, target in enumerate(tps, 1):
        given = rr_labels[i - 1] if rr_labels and i <= len(rr_labels) else None
        out.append((f"TP{i}  {price(symbol, target)}  {given or rr_text(entry, sl, target)}", target, BLUE))
    return out


def spread(want: Sequence[float], gap: float, bottom: float, top: float) -> List[float]:
    """Label centres (pixels, in price order) pushed apart until no two are closer than `gap`, then shifted
    to stay inside [bottom, top]."""
    ys = list(want)
    for _ in range(50):  # spread overlapping neighbours symmetrically
        moved_any = False
        for i in range(1, len(ys)):
            d = ys[i] - ys[i - 1]
            if d < gap - 0.5:
                push = (gap - d) / 2
                ys[i - 1] -= push
                ys[i] += push
                moved_any = True
        if not moved_any:
            break
    shift = max(0.0, ys[-1] - top) - max(0.0, bottom - ys[0])
    return [y - shift for y in ys]


def draw_chart(
    symbol: str,
    side: str,
    order: str,
    entry: float,
    sl: float,
    tps: Sequence[float],
    bars: np.ndarray,
    title: str,
    ylim: Tuple[float, float],
    rr_labels: Optional[Sequence[Optional[str]]] = None,
) -> bytes:
    """Draw the live order box after the last candle; returns the finished PNG."""
    _, opens, highs, lows, closes = bars.T
    n = len(bars)
    regular, bold = _font(REGULAR, 13), _font(BOLD, 15, True)
    last = n - 1
    box_left = last + 1.5
    right = last + max(8, round(0.45 * n))
    box_right = right
    lo, hi = ylim

    with _LOCK, rc_context({"axes.grid": False, "lines.scale_dashes": False}):
        fig = Figure(figsize=(WIDTH / DPI, HEIGHT / DPI), dpi=DPI, facecolor="white")
        canvas = FigureCanvasAgg(fig)
        # Header ends at y=200; leave a little breathing room above the chart.
        ax = fig.add_axes(
            (45 / WIDTH, 45 / HEIGHT, (WIDTH - 190) / WIDTH, (HEIGHT - 255) / HEIGHT), facecolor="white"
        )
        ax.set_xlim(-1, right)
        ax.set_ylim(lo, hi)
        ax.set_xticks([])
        ax.tick_params(axis="x", which="both", bottom=False, top=False, labelbottom=False)
        ax.yaxis.tick_right()
        ax.yaxis.set_major_locator(MaxNLocator(nbins=9))
        places = decimals(symbol)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.{places}f}"))
        ax.minorticks_off()
        ax.tick_params(axis="y", which="both", length=0, pad=10, labelcolor="#555555")
        for name, spine in ax.spines.items():
            spine.set_visible(name == "right")
            spine.set_color("#DDDDDD")
            spine.set_linewidth(points(1))
        for label in ax.get_yticklabels():
            label.set_fontproperties(regular)

        for bottom, top, color, alpha in ((entry, sl, CHARCOAL, 0.18), (tps[-1], entry, BLUE, 0.10)):
            ax.add_patch(
                Rectangle(
                    (box_left, min(bottom, top)),
                    box_right - box_left,
                    abs(top - bottom),
                    facecolor=to_rgba(color, alpha),
                    edgecolor=color,
                    linewidth=points(1.5),
                    zorder=1,
                )
            )

        for i, open_, high, low, close in zip(range(n), opens, highs, lows, closes):
            color = BLUE if close >= open_ else NAVY
            ax.vlines(i, low, high, color=color, linewidth=points(1.5), zorder=3)
            if close == open_:
                ax.hlines(open_, i - 0.3, i + 0.3, color=color, linewidth=points(1.5), zorder=4)
            else:
                ax.add_patch(
                    Rectangle(
                        (i - 0.3, min(open_, close)),
                        0.6,
                        abs(close - open_),
                        facecolor=color,
                        edgecolor=color,
                        linewidth=0,
                        zorder=4,
                    )
                )

        ax.hlines(entry, box_left, box_right, color="#111111", linewidth=points(2), zorder=5)
        ax.hlines(sl, box_left, box_right, color=CHARCOAL, linewidth=points(1.5), zorder=5)
        for target in tps:
            ax.hlines(
                target,
                box_left,
                box_right,
                color=BLUE,
                linewidth=points(1.5),
                linestyle=(0, (6, 4)),
                zorder=5,
            )

        # Labels keep price order (bottom to top) and sit on their line; close ones are pushed apart evenly
        # around where they want to be, then kept inside the plot.
        labels = _labels(symbol, side, order, entry, sl, tps, rr_labels)
        canvas.draw()
        to_px = ax.transData.transform
        gap = 36  # label height in pixels plus a little air
        want = [float(to_px((right, level))[1]) for _, level, _ in labels]
        order_idx = sorted(range(len(labels)), key=lambda k: (labels[k][1], k))
        bottom_px = float(ax.transAxes.transform((0, 0))[1]) + gap / 2
        top_px = float(ax.transAxes.transform((0, 1))[1]) - gap / 2
        placed = dict(zip(order_idx, spread([want[k] for k in order_idx], gap, bottom_px, top_px)))
        for k in order_idx:
            text, level, color = labels[k]
            dy = placed[k] - want[k]
            moved = abs(dy) > 14
            ax.annotate(
                text,
                (right, level),
                xytext=(-points(16), points(dy)),
                textcoords="offset points",
                ha="right",
                va="center",
                fontproperties=bold,
                color=color,
                bbox=dict(boxstyle="round,pad=0.3", facecolor="white", edgecolor="none"),
                zorder=6,
                arrowprops=(
                    dict(arrowstyle="-", color=color, linewidth=points(1), shrinkA=0, shrinkB=0)
                    if moved
                    else None
                ),
            )

        buffer = io.BytesIO()
        fig.savefig(buffer, format="png", dpi=DPI, facecolor="white", transparent=False)

    # Pillow decorations preserve the original wordmark's alpha coverage.
    buffer.seek(0)
    with Image.open(buffer) as saved:
        image = saved.convert("RGBA")
    if LOGO.exists():
        with Image.open(LOGO) as source:
            logo = source.convert("RGBA")
        watermark = black_logo(logo, 1100, 0.07)
        image.alpha_composite(watermark, ((WIDTH - watermark.width) // 2, (HEIGHT - watermark.height) // 2))
        head = black_logo(logo, 460)
        image.alpha_composite(head, ((WIDTH - head.width) // 2, 18))
    ImageDraw.Draw(image).text(
        (WIDTH // 2, 168), title, font=_pil_font(REGULAR, 30), fill="#222222", anchor="mt"
    )
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def signal_window(allbars: np.ndarray, box_lo: float, box_hi: float) -> Tuple[np.ndarray, float, float]:
    """Zoom rule: the price window is the trade box plus 0.6x its height on each side (stretched to include
    the current price). Show the recent candles that sit inside that window (24 to 80)."""
    h = box_hi - box_lo
    now = float(allbars[-1, 4])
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


def fit_ylim(bars: np.ndarray, win_lo: float, win_hi: float, h: float) -> Tuple[float, float]:
    lo, hi = min(float(bars[:, 3].min()), win_lo), max(float(bars[:, 2].max()), win_hi)
    lo, hi = max(lo, win_lo - 1.2 * h), min(hi, win_hi + 1.2 * h)
    pad = 0.06 * (hi - lo)
    return lo - pad, hi + pad


def render_signal(
    symbol: str,
    side: str,
    entry: float,
    sl: float,
    tps: Sequence[float],
    bars_by_tf: Bars,
    *,
    order: str = "LIMIT",
    tf: Optional[str] = None,
    rr_labels: Optional[Sequence[Optional[str]]] = None,
) -> Dict[str, Any]:
    """Draw a live order. Returns {"png": bytes, "tf", "bars", "ylim"}; tf is the timeframe key ("5", "60")."""
    entry, sl = float(entry), float(sl)
    targets = [float(t) for t in tps]
    if not targets:
        raise ValueError("the signal has no targets")
    side = "sell" if str(side).lower().startswith("sell") else "buy"
    order = str(order).upper() if str(order).upper() in ORDER_NAMES else "LIMIT"
    box_lo, box_hi = min(sl, entry, *targets), max(sl, entry, *targets)
    tf = tf or pick_tf(bars_by_tf, box_lo, box_hi)
    allbars = tf_rows(bars_by_tf, tf)
    bars, win_lo, win_hi = signal_window(allbars, box_lo, box_hi)
    ylim = fit_ylim(bars, win_lo, win_hi, box_hi - box_lo)
    title = f"{short(symbol)} {TF_NAMES[tf]}  ·  {side.title()} {ORDER_NAMES[order]}"
    png = draw_chart(symbol, side, order, entry, sl, targets, bars, title, ylim, rr_labels=rr_labels)
    return {"png": png, "tf": tf, "bars": len(bars), "ylim": ylim}
