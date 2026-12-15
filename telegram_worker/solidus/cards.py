"""Quiet red and black cards for the Solidus channel (shared by eod, news, desk and the chart).

Pure Pillow, imported lazily: this module imports without Pillow (only drawing needs it). The fonts are
matplotlib's bundled DejaVu Sans files, found on disk without importing matplotlib (Pillow's scalable
default font is used when they are missing). No network, nothing raises on bad text.

Design system (v2, "less is more"), the same for every picture:
- black canvas 2000 px wide, generous margins (MARGIN), lots of empty space, one focal point;
- a top bar: the small wordmark top left, the date or context muted top right (draw_topbar);
- one type scale: META 24 (top bar, footer), LABEL 26 (tracked caps labels), SMALL 30, BODY 36,
  LEAD 48, HERO 156;
- thin hairlines (HAIR) instead of filled panels; no zebra rows, no boxed tiles, no legends;
- the red accent once or twice per picture (the wordmark bar plus at most one mark).

API (coordinates are pixels, y grows downwards):

    W, H = 2000, 1250; MARGIN = 110; TOP_Y = 74 (top bar centre line)
    new_canvas(w=W, h=H) -> Image                          RGB image filled with theme.BG
    font(size, bold=False); text_width(text, size, bold=False) -> int
    fit_size(text, size, max_width, bold=False, min_size=14) -> int
    clip_text(text, size, max_width, bold=False) -> str    cut with "..." so it fits max_width
    draw_text(img, xy, text, *, size=30, bold=False, fill=INK, anchor="la", max_width=None) -> int
    draw_runs(img, xy, runs, *, size=SMALL, align="l") -> int
                                                           one line made of (text, colour, bold) pieces
                                                           on one baseline (xy y is the baseline)
    draw_caps(img, xy, text, *, size=LABEL, fill=MUTED, tracking=0.14, anchor="l") -> int
                                                           tracked capitals, vertically centred on xy
    draw_wordmark(img, cx, top, size=34, *, align="center") -> (left, right)
                                                           red bar + SOLIDUS + SIGNAL ENGINE; align
                                                           "left" or "right" anchors that edge at cx
    draw_topbar(img, context="", *, y=TOP_Y, margin=None) -> int
                                                           wordmark left, context right; returns the y
                                                           where content may start
    hairline(img, y, x0=MARGIN, x1=None, colour=HAIR, width=2) -> None
    dot(img, cx, cy, r, *, filled=True, colour=RED, width=3) -> None
    draw_header(img, title, subtitle="") -> int            top bar (subtitle as its context) and the title;
                                                           returns the content top y
    draw_table(img, top, columns, rows, *, accent_cols=(), left=MARGIN, right=None, row_h=62, size=28,
               aligns=None, header=True) -> int            muted caps header and a hairline, then plain
                                                           rows (no panels). A Cell is a str or
                                                           (str, colour). Returns the y below the last row
                                                           (top + row_h * (rows + 1 if header else rows))
    draw_footer(img, text, *, right=DISCLAIMER) -> None    one muted line at the bottom, text left,
                                                           `right` on the right
    draw_watermark(img, opacity=WATERMARK) -> None         one large faint SOLIDUS in the middle; new_canvas
                                                           puts it behind the content of every card
    to_png(img) -> bytes
"""

from __future__ import annotations

import importlib.util
import io
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional, Sequence, Tuple, Union

from . import theme
from .emoji import HANDLE

if TYPE_CHECKING:  # pragma: no cover - typing only; Pillow is imported where it is used
    from PIL import Image

W, H = 2000, 1250
MARGIN = 110
TOP_Y = 74
CONTENT_TOP = 150
FOOTER_FROM_BOTTOM = 62  # footer centre line, measured up from the bottom edge

# type scale (pixels)
META = 24
LABEL = 26
SMALL = 30
BODY = 36
LEAD = 48
HERO = 156

HAIR = "#232327"  # hairlines: a touch above the background
DIM = "#5C5C62"  # tertiary text, between MUTED and the background

WATERMARK = 0.055  # opacity of the large SOLIDUS behind every picture

Cell = Union[str, Tuple[str, str]]
Run = Tuple[str, str, bool]


def _font_dir() -> Optional[Path]:
    """matplotlib's bundled ttf folder, located without importing matplotlib."""
    try:
        spec = importlib.util.find_spec("matplotlib")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        folder = Path(location) / "mpl-data" / "fonts" / "ttf"
        if (folder / "DejaVuSans.ttf").exists():
            return folder
    return None


FONT_DIR = _font_dir()
REGULAR = str(FONT_DIR / "DejaVuSans.ttf") if FONT_DIR else ""
BOLD = str(FONT_DIR / "DejaVuSans-Bold.ttf") if FONT_DIR else ""


def _rgb(colour: str, alpha: int = 255) -> Tuple[int, int, int, int]:
    value = colour.lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), alpha)


def _draw(img: "Image.Image") -> Any:
    from PIL import ImageDraw

    return ImageDraw.Draw(img)


@lru_cache(maxsize=64)
def font(size: int, bold: bool = False) -> Any:
    """DejaVu Sans at `size` pixels; Pillow's scalable default font when the files are missing."""
    from PIL import ImageFont

    path = BOLD if bold else REGULAR
    size = max(1, int(size))
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def text_width(text: str, size: int, bold: bool = False) -> int:
    try:
        return int(round(font(size, bold).getlength(str(text))))
    except Exception:
        return len(str(text)) * size // 2


def fit_size(text: str, size: int, max_width: int, bold: bool = False, min_size: int = 14) -> int:
    """The largest size <= `size` (not below min_size) at which `text` fits in max_width pixels."""
    size = int(size)
    while size > min_size and text_width(text, size, bold) > max_width:
        size -= 1
    return size


def clip_text(text: str, size: int, max_width: int, bold: bool = False) -> str:
    """`text` cut at the end with "..." so it fits in max_width pixels (unchanged when it already fits)."""
    text = str(text)
    if text_width(text, size, bold) <= max_width:
        return text
    while text and text_width(text + "...", size, bold) > max_width:
        text = text[:-1]
    return text.rstrip() + "..." if text else ""


def new_canvas(w: int = W, h: int = H, *, watermark: bool = True) -> "Image.Image":
    """A black canvas with the watermark already on it, so the content is drawn over the mark."""
    from PIL import Image

    img = Image.new("RGB", (int(w), int(h)), theme.BG)
    if watermark:
        draw_watermark(img)
    return img


def draw_text(
    img: "Image.Image",
    xy: Tuple[float, float],
    text: str,
    *,
    size: int = 30,
    bold: bool = False,
    fill: str = theme.INK,
    anchor: str = "la",
    max_width: Optional[int] = None,
) -> int:
    """One line of text; shrunk to max_width when given. Returns the drawn width in pixels."""
    text = str(text)
    if max_width:
        size = fit_size(text, size, int(max_width), bold)
        text = clip_text(text, size, int(max_width), bold)
    _draw(img).text(xy, text, font=font(size, bold), fill=fill, anchor=anchor)
    return text_width(text, size, bold)


def runs_width(runs: Sequence[Run], size: int) -> int:
    return sum(text_width(text, size, bold) for text, _, bold in runs)


def draw_runs(
    img: "Image.Image", xy: Tuple[float, float], runs: Sequence[Run], *, size: int = SMALL, align: str = "l"
) -> int:
    """One line made of (text, colour, bold) pieces on a shared baseline at xy[1]. Returns the width."""
    total = runs_width(runs, size)
    x = float(xy[0]) - (total if align == "r" else total / 2 if align == "m" else 0)
    draw = _draw(img)
    for text, colour, bold in runs:
        draw.text((x, xy[1]), str(text), font=font(size, bold), fill=colour, anchor="ls")
        x += text_width(text, size, bold)
    return total


def caps_width(text: str, size: int = LABEL, tracking: float = 0.14, bold: bool = True) -> int:
    text = str(text).upper()
    if not text:
        return 0
    return sum(text_width(ch, size, bold) for ch in text) + round(size * tracking) * (len(text) - 1)


def draw_caps(
    img: "Image.Image",
    xy: Tuple[float, float],
    text: str,
    *,
    size: int = LABEL,
    fill: str = theme.MUTED,
    tracking: float = 0.14,
    anchor: str = "l",
    bold: bool = True,
) -> int:
    """Tracked capitals, vertically centred on xy[1]; anchor "l", "m" or "r" on xy[0]. Returns the width."""
    text = str(text).upper()
    total = caps_width(text, size, tracking, bold)
    x = float(xy[0]) - (total if anchor == "r" else total / 2 if anchor == "m" else 0)
    step = round(size * tracking)
    draw = _draw(img)
    for ch in text:
        draw.text((x, xy[1]), ch, font=font(size, bold), fill=fill, anchor="lm")
        x += text_width(ch, size, bold) + step
    return total


def draw_wordmark(
    img: "Image.Image", cx: int, top: int, size: int = 34, *, align: str = "center"
) -> Tuple[int, int]:
    """Red bar, SOLIDUS in off-white bold, SIGNAL ENGINE in muted grey. `align` "center" centres the mark
    on cx; "left" or "right" puts that edge at cx. Returns (left, right) x of the mark.
    """
    first, rest = (theme.BRAND_SHORT, theme.BRAND[len(theme.BRAND_SHORT) :].strip() or theme.BRAND)
    bar_w, bar_h, gap, space = (round(size * 0.8), max(3, round(size * 0.16)), round(size * 0.5), size // 2)
    w_first, w_rest = text_width(first, size, True), text_width(rest, size)
    total = bar_w + gap + w_first + space + w_rest
    if align == "left":
        left = int(cx)
    elif align == "right":
        left = int(cx - total)
    else:
        left = int(cx - total / 2)
    draw = _draw(img)
    mid = top + size * 0.55
    draw.rectangle((left, mid - bar_h / 2, left + bar_w, mid + bar_h / 2), fill=theme.RED)
    x = left + bar_w + gap
    draw.text((x, mid), first, font=font(size, True), fill=theme.INK, anchor="lm")
    draw.text((x + w_first + space, mid), rest, font=font(size), fill=theme.MUTED, anchor="lm")
    return left, left + total


def draw_topbar(
    img: "Image.Image", context: str = "", *, y: int = TOP_Y, margin: Optional[int] = None
) -> int:
    """The small wordmark top left and the context (date, pair) muted top right, both centred on y, inset
    `margin` pixels (MARGIN by default). Returns the y where content may start."""
    margin = MARGIN if margin is None else int(margin)
    _, mark_right = draw_wordmark(img, margin, int(y - META * 0.55), META, align="left")
    mark_right += 28 + draw_text(
        img, (mark_right + 28, y), HANDLE, size=META, bold=True, fill=theme.RED, anchor="lm"
    )
    if context:
        room = img.width - margin - mark_right - 60
        draw_text(
            img, (img.width - margin, y), context, size=META, fill=theme.MUTED, anchor="rm", max_width=room
        )
    return CONTENT_TOP


def hairline(
    img: "Image.Image",
    y: float,
    x0: Optional[float] = None,
    x1: Optional[float] = None,
    *,
    colour: str = HAIR,
    width: int = 2,
) -> None:
    x0 = MARGIN if x0 is None else x0
    x1 = img.width - MARGIN if x1 is None else x1
    _draw(img).line((x0, y, x1, y), fill=colour, width=width)


def dot(
    img: "Image.Image",
    cx: float,
    cy: float,
    r: float,
    *,
    filled: bool = True,
    colour: str = theme.RED,
    width: int = 3,
) -> None:
    """A small circle: filled, or hollow with an outline `width` pixels thick."""
    box = (cx - r, cy - r, cx + r, cy + r)
    if filled:
        _draw(img).ellipse(box, fill=colour)
    else:
        _draw(img).ellipse(box, outline=colour, width=width)


def draw_watermark(img: "Image.Image", opacity: float = WATERMARK) -> None:
    """One large SOLIDUS in the middle of the picture, very faint."""
    from PIL import Image as PILImage

    size = fit_size(theme.BRAND_SHORT, int(img.height * 0.3), int(img.width * 0.8), True)
    ink = _rgb(theme.INK, max(0, min(255, round(255 * opacity))))
    layer = PILImage.new("RGBA", img.size, (0, 0, 0, 0))
    centre = (img.width / 2, img.height / 2)
    _draw(layer).text(centre, theme.BRAND_SHORT, font=font(size, True), fill=ink, anchor="mm")
    base = img.convert("RGBA")
    base.alpha_composite(layer)
    img.paste(base.convert(img.mode))


def draw_header(img: "Image.Image", title: str, subtitle: str = "") -> int:
    """Top bar (wordmark left, `subtitle` as the muted context right), then the title in bold on the left.
    Returns the y where content may start."""
    top = draw_topbar(img, subtitle)
    if title:
        draw_text(
            img,
            (MARGIN, top + 20),
            title,
            size=LEAD,
            bold=True,
            anchor="lm",
            max_width=img.width - 2 * MARGIN,
        )
    return top + 70


def _cell(value: Cell) -> Tuple[str, Optional[str]]:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return str(value[0]), str(value[1])
    return str(value), None


def draw_table(
    img: "Image.Image",
    top: int,
    columns: Sequence[str],
    rows: Sequence[Sequence[Cell]],
    *,
    accent_cols: Iterable[int] = (),
    left: int = MARGIN,
    right: Optional[int] = None,
    row_h: int = 62,
    size: int = 28,
    aligns: Optional[Sequence[str]] = None,
    header: bool = True,
) -> int:
    """A plain table: muted tracked caps header over a hairline, then rows with no panels. Returns the y
    below the last row."""
    right = img.width - MARGIN if right is None else int(right)
    ncol = len(columns)
    if ncol == 0:
        return int(top)
    accents = set(accent_cols)
    aligns = list(aligns or (["l"] + ["r"] * (ncol - 1)))
    aligns += ["r"] * (ncol - len(aligns))
    pad = 20
    body = [[_cell(row[i]) if i < len(row) else ("", None) for i in range(ncol)] for row in rows]
    head = [str(c).upper() for c in columns]
    head_size = max(14, size - 8)
    need = [
        max([caps_width(head[i], head_size) if header else 0] + [text_width(r[i][0], size) for r in body])
        + 2 * pad
        for i in range(ncol)
    ]
    avail = right - left
    total = sum(need) or 1
    if total <= avail:  # spread the spare room evenly
        extra = (avail - total) / ncol
        widths = [n + extra for n in need]
    else:  # too wide: shrink every column in proportion, text shrinks to fit below
        widths = [n * avail / total for n in need]
    xs = [left + sum(widths[:i]) for i in range(ncol)]
    xs[0] -= pad  # the first column starts on the margin
    draw = _draw(img)

    def put(i: int, y: float, text: str, colour: str, sz: int, bold: bool) -> None:
        inner = int(widths[i] - 2 * pad)
        sz = fit_size(text, sz, max(inner, 10), bold)
        text = clip_text(text, sz, max(inner, 10), bold)
        if aligns[i] == "r":
            draw.text((xs[i] + widths[i] - pad, y), text, font=font(sz, bold), fill=colour, anchor="rm")
        else:
            draw.text((xs[i] + pad, y), text, font=font(sz, bold), fill=colour, anchor="lm")

    y = float(top)
    if header:
        for i in range(ncol):
            inner_l = xs[i] + pad
            inner_r = xs[i] + widths[i] - pad
            if aligns[i] == "r":
                draw_caps(img, (inner_r, y + row_h / 2), head[i], size=head_size, anchor="r")
            else:
                draw_caps(img, (inner_l, y + row_h / 2), head[i], size=head_size)
        y += row_h
        draw.line((left, y - 6, right, y - 6), fill=HAIR, width=2)
    for row in body:
        for i, (text, colour) in enumerate(row):
            colour = colour or (theme.RED if i in accents else theme.INK)
            put(i, y + row_h / 2, text, colour, size, False)
        y += row_h
    return int(y)


def draw_footer(img: "Image.Image", text: str, *, right: Optional[str] = theme.DISCLAIMER) -> None:
    """One muted line at the bottom: `text` on the left, `right` (the disclaimer by default) on the right."""
    y = img.height - FOOTER_FROM_BOTTOM
    r_w = 0
    if right:
        r_w = draw_text(img, (img.width - MARGIN, y), right, size=META, fill=DIM, anchor="rm")
    if text:
        max_w = img.width - 2 * MARGIN - r_w - 60
        draw_text(img, (MARGIN, y), text, size=META, fill=DIM, anchor="lm", max_width=max_w)


def to_png(img: "Image.Image") -> bytes:
    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()
