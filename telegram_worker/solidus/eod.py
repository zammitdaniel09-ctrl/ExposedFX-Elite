"""Solidus end-of-day post: a quiet red and black results card plus a short house-style caption.

build_eod(now_utc, ledger) reports the UTC day that just ended when it runs in the first hours after
midnight (before EOD_CUTOFF_HOUR), otherwise the current UTC day. The title is "End of day" for a day
already over and for the scheduled 22:05 UTC run (3 hours or less of the UTC day left), "Today so far"
only when more than FINAL_HOURS_LEFT hours of the UTC day remain (review S8). Every number comes from the
ledger and follows its result convention (furthest target reached, or -1R on a stop with no target
first; cancelled and unfilled signals have no result). Nothing here raises: errors are logged with a
"[SOLIDUS EOD ...]" tag and the call returns None (or a text-only Post when only the picture failed).

The picture (v2): the day's net R is the one focal point, net pips beside it, one quiet line of counts,
then only the trades that filled (time, side, entry, outcome, R), at most MAX_ROWS with "+N more" beneath.
Cancelled signals are only a count.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from telegram_worker.solidus import emoji, theme
from telegram_worker.solidus.ledger import TradeRow
from telegram_worker.solidus.types import Post

log = logging.getLogger("solidus.eod")

EOD_CUTOFF_HOUR = 3  # before 03:00 UTC the report covers yesterday
FINAL_HOURS_LEFT = 3  # with this much of the UTC day left or less, today's report is titled "End of day"
MAX_ROWS = 8  # filled trades listed on the picture; the rest are "+N more"
FOOTER = "Engine results. Not financial advice."
OUTCOMES = {
    "pending": "Pending",
    "open": "Open",
    "tp1": "TP1 reached",
    "tp2": "TP2 reached",
    "tp3": "TP3 reached",
    "stopped": "Stopped",
    "cancelled": "Cancelled",
}


@dataclass(frozen=True)
class Totals:
    signals: int
    filled: int
    cancelled: int
    tp1_plus: int
    stopped: int
    open: int
    pending: int
    net_pips: float
    net_r: float


def totals(rows: Sequence[TradeRow]) -> Totals:
    """Day totals. 'stopped' counts trades stopped with no target first (a stop after TP1 is a TP1)."""
    return Totals(
        signals=len(rows),
        filled=sum(1 for r in rows if r.filled_at is not None),
        cancelled=sum(1 for r in rows if r.state == "cancelled"),
        tp1_plus=sum(1 for r in rows if r.tp_hit >= 1),
        stopped=sum(1 for r in rows if r.state == "stopped"),
        open=sum(1 for r in rows if r.state in ("open", "tp1", "tp2") and not r.stopped),
        pending=sum(1 for r in rows if r.state == "pending"),
        net_pips=round(sum(r.result_pips for r in rows if r.result_pips is not None), 1),
        net_r=round(sum(r.result_r for r in rows if r.result_r is not None), 2),
    )


def report_day(now_utc: dt.datetime) -> tuple[dt.date, bool]:
    """(UTC date to report, True when that day is complete)."""
    now = _utc(now_utc)
    if now.hour < EOD_CUTOFF_HOUR:
        return (now - dt.timedelta(days=1)).date(), True
    return now.date(), False


def is_final(day: dt.date, now_utc: dt.datetime) -> bool:
    """True when the report on `day` is titled "End of day": the day is over, or it is today and no more
    than FINAL_HOURS_LEFT hours of the UTC day are left (the scheduled 22:05 UTC run).
    """
    now = _utc(now_utc)
    if day < now.date():
        return True
    if day > now.date():
        return False
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), dt.timezone.utc)
    return end - now <= dt.timedelta(hours=FINAL_HOURS_LEFT)


def title_text(final: bool) -> str:
    return "End of day" if final else "Today so far"


def _utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def day_label(day: dt.date) -> str:
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b %Y')}"


def fmt_pips(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:+.1f}".replace("+0.0", "0.0").replace("-0.0", "0.0")


def fmt_r(value: Optional[float]) -> str:
    if value is None:
        return "-"
    text = f"{value:+.2f}".rstrip("0").rstrip(".")
    return ("0" if text in ("+0", "-0") else text) + "R"


def fmt_price(value: float) -> str:
    return f"{value:,.3f}"


def outcome(row: TradeRow) -> str:
    return OUTCOMES.get(row.state, row.state.title())


def _hhmm(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%H:%M")


# caption ---------------------------------------------------------------------------------------------


def _utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


class _Text:
    """Plain text plus Telethon entities with UTF-16 offsets."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.entities: list[Any] = []
        self.offset = 0

    def add(self, text: str, kind: Optional[type] = None) -> None:
        if not text:
            return
        if kind is not None:
            self.entities.append(kind(offset=self.offset, length=_utf16_len(text)))
        self.parts.append(text)
        self.offset += _utf16_len(text)

    def add_emoji(self, text: str, entities: list[Any]) -> None:
        for entity in entities:
            entity.offset += self.offset
            self.entities.append(entity)
        self.parts.append(text)
        self.offset += _utf16_len(text)

    def text(self) -> str:
        return "".join(self.parts)


def build_caption(
    rows: Sequence[TradeRow],
    day: dt.date,
    complete: bool,
    *,
    registry: Any = None,
    final: Optional[bool] = None,
) -> tuple[str, list[Any]]:
    """House-style caption: bold labels, numbers as code, disclaimer in italics. `complete` means the day
    is over (no "Still open" lines); `final` picks the title ("End of day"), defaulting to `complete`.
    """
    from telethon.tl.types import MessageEntityBold, MessageEntityCode, MessageEntityItalic

    final = complete if final is None else final
    out = _Text()
    out.add_emoji(*emoji.render("RESULTS"))
    out.add(" ")
    out.add(f"SOLIDUS · {title_text(final)}", MessageEntityBold)
    out.add(f"\n{day_label(day)} · XAUUSD\n\n")
    if not rows:
        out.add("No signals from the engine " + ("that day" if complete else "so far today") + ".\n\n")
    else:
        t = totals(rows)
        lines = [
            ("Signals", str(t.signals)),
            ("Filled", str(t.filled)),
            ("Cancelled", str(t.cancelled)),
            ("TP1 or better", str(t.tp1_plus)),
            ("Stopped", str(t.stopped)),
        ]
        if not complete and (t.open or t.pending):
            lines.append(("Still open", str(t.open)))
            lines.append(("Pending", str(t.pending)))
        for label, value in lines:
            out.add(label, MessageEntityBold)
            out.add(" = ")
            out.add(value, MessageEntityCode)
            out.add("\n")
        out.add("Net", MessageEntityBold)
        out.add(" = ")
        out.add(f"{fmt_pips(t.net_pips)} pips", MessageEntityCode)
        out.add(" · ")
        out.add(fmt_r(t.net_r), MessageEntityCode)
        out.add("\n\n")
    out.add(FOOTER, MessageEntityItalic)
    out.add("\n")
    out.add_emoji(*emoji.render("BRAND"))
    out.add(" ")
    out.add(emoji.HANDLE, MessageEntityBold)
    return out.text(), out.entities


# picture ---------------------------------------------------------------------------------------------

PICTURE_FOOTER_RIGHT = "Times in UTC  ·  R = furthest target reached, or -1R at the stop"
ROW_H = 62
EMPTY_HEIGHT = 560


def _outcome_cell(row: TradeRow) -> tuple[str, str]:
    """Outcome text and colour for a filled trade: targets in off-white, stops and open trades muted."""
    label = outcome(row)
    if row.tp_hit and row.stopped:
        label += ", then stop"
    return label, (theme.INK if row.tp_hit else theme.MUTED)


def _r_cell(row: TradeRow) -> tuple[str, str]:
    if row.result_r is None:
        return "-", theme.MUTED
    return fmt_r(row.result_r), (theme.MUTED if row.result_r < 0 else theme.INK)


def counts_runs(t: Totals) -> list[tuple[str, str, bool]]:
    """The quiet counts line: numbers in off-white, words muted, joined by middle dots."""
    items = [
        (t.signals, "signal" if t.signals == 1 else "signals"),
        (t.filled, "filled"),
        (t.tp1_plus, "TP1 or better"),
        (t.stopped, "stopped"),
        (t.cancelled, "cancelled"),
    ]
    runs: list[tuple[str, str, bool]] = []
    for i, (number, word) in enumerate(items):
        if i:
            runs.append(("   ·   ", theme.MUTED, False))
        runs.append((str(number), theme.INK, True))
        runs.append((" " + word, theme.MUTED, False))
    return runs


def _empty_png(cards: Any, day: dt.date, complete: bool, final: bool) -> bytes:
    img = cards.new_canvas(cards.W, EMPTY_HEIGHT)
    cards.draw_topbar(img, f"{title_text(final)}  ·  {day_label(day)}")
    mid = (cards.TOP_Y + 40 + img.height - cards.FOOTER_FROM_BOTTOM - 20) // 2
    when = "that day." if complete else ("today." if final else "so far today.")
    sentence = "No signals from the engine " + when
    cards.draw_text(img, (img.width // 2, mid), sentence, size=cards.LEAD, anchor="mm")
    cards.draw_footer(img, FOOTER, right="")
    return cards.to_png(img)


def render_png(
    rows: Sequence[TradeRow],
    day: dt.date,
    complete: bool,
    *,
    now_utc: Optional[dt.datetime] = None,
    final: Optional[bool] = None,
) -> bytes:
    """The end-of-day card as PNG bytes (raises on failure; build_eod catches). `final` picks the title
    ("End of day" or "Today so far") and defaults to `complete`."""
    from telegram_worker.solidus import cards

    final = complete if final is None else final
    if not rows:
        return _empty_png(cards, day, complete, final)

    t = totals(rows)
    filled = [r for r in rows if r.filled_at is not None]
    shown = filled[:MAX_ROWS]
    hidden = len(filled) - len(shown)
    left, right = cards.MARGIN, cards.W - cards.MARGIN

    label_y = 214
    hero_base = label_y + 172
    counts_base = hero_base + 86
    rule_y = counts_base + 58
    first_row = rule_y + 20 + ROW_H // 2
    last = first_row + ROW_H * (max(len(shown), 1) - 1)
    end = last + (ROW_H if hidden else 0)
    height = min(cards.H, end + 160)

    img = cards.new_canvas(cards.W, height)
    cards.draw_topbar(img, f"{day_label(day)}  ·  XAUUSD")

    label = title_text(final)
    if not final and now_utc is not None:
        label += f"  ·  to {_utc(now_utc).strftime('%H:%M')} UTC"
    cards.draw_caps(img, (left, label_y), label)

    # the focal point: net R, with net pips beside it
    hero = fmt_r(t.net_r)
    hero_w = cards.draw_text(img, (left - 6, hero_base), hero, size=cards.HERO, bold=True, anchor="ls")
    cards.draw_runs(
        img,
        (left - 6 + hero_w + 44, hero_base),
        [(fmt_pips(t.net_pips), theme.INK, False), (" pips", theme.MUTED, False)],
        size=cards.LEAD,
    )
    cards.draw_runs(img, (left, counts_base), counts_runs(t), size=cards.SMALL)
    cards.hairline(img, rule_y)

    if not shown:
        cards.draw_text(
            img, (left, first_row), "No signal filled.", size=cards.BODY, fill=theme.MUTED, anchor="lm"
        )
    # columns: time, side, entry, outcome on the left half; R on the right margin
    xs = (left, left + 190, left + 360, left + 700)
    size = cards.BODY - 4
    for i, row in enumerate(shown):
        y = first_row + i * ROW_H
        cards.draw_text(img, (xs[0], y), _hhmm(row.posted_at), size=size, fill=theme.MUTED, anchor="lm")
        cards.draw_text(img, (xs[1], y), row.signal.side.upper(), size=size, anchor="lm")
        cards.draw_text(img, (xs[2], y), fmt_price(row.signal.entry), size=size, anchor="lm")
        text, colour = _outcome_cell(row)
        cards.draw_text(
            img, (xs[3], y), text, size=size, fill=colour, anchor="lm", max_width=right - xs[3] - 260
        )
        text, colour = _r_cell(row)
        cards.draw_text(img, (right, y), text, size=size, bold=True, fill=colour, anchor="rm")
    if hidden:
        more = f"+{hidden} more"
        cards.draw_text(img, (left, last + ROW_H), more, size=cards.SMALL, fill=theme.MUTED, anchor="lm")

    cards.draw_footer(img, FOOTER, right=PICTURE_FOOTER_RIGHT)
    return cards.to_png(img)


# entry -----------------------------------------------------------------------------------------------


async def build_eod(
    now_utc: dt.datetime, ledger: Any, *, day: Optional[dt.date] = None, registry: Any = None
) -> Optional[Post]:
    """The end-of-day post for the UTC day just ended, or today's (titled "End of day" from 21:00 UTC,
    "Today so far" before). None on failure."""
    try:
        now = _utc(now_utc)
        if day is None:
            day, complete = report_day(now)
        else:
            complete = day < now.date()
        final = complete or is_final(day, now)
        rows = list(ledger.day(day))
        text, entities = build_caption(rows, day, complete, registry=registry, final=final)
    except Exception as exc:
        log.warning("[SOLIDUS EOD FAILED] %s: %s", type(exc).__name__, exc)
        return None
    png: Optional[bytes] = None
    try:
        png = await asyncio.to_thread(render_png, rows, day, complete, now_utc=now, final=final)
    except Exception as exc:
        log.warning("[SOLIDUS EOD IMAGE FAILED] %s: %s", type(exc).__name__, exc)
    return Post(text=text, entities=entities, image_png=png, name=f"eod-{day.isoformat()}")
