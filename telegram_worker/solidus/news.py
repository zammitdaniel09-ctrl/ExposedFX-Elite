"""Solidus daily news post: today's USD high and medium impact events from the Forex Factory week calendar.

build_news(now_utc) -> Post | None. "Today" is the New York date of now_utc. The picture is a quiet red and black
card (New York time large, UTC small, a red dot for High or a hollow one for Medium, the event, forecast and
previous as one muted line); the caption lists the high impact events with their New York times. The week's JSON is cached in DATA_DIR/solidus_ff_week.json and reused while it is younger
than 6 hours (the site rate-limits). Any fetch or parse failure returns None and logs; nothing raises.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from telegram_worker.solidus import emoji, theme
from telegram_worker.solidus.types import Post

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CACHE_NAME = "solidus_ff_week.json"
CACHE_MAX_AGE = 6 * 3600
FETCH_TIMEOUT = 10
FETCH_ATTEMPTS = 2  # one try plus one retry
RETRY_PAUSE = 2.0
NY = ZoneInfo("America/New_York")
KEEP_IMPACTS = ("High", "Medium")
WIDTH, HEIGHT = (2000, 1250)  # the card is WIDTH wide; its height fits the rows, at most HEIGHT
EMPTY_HEIGHT = 560
MIN_HEIGHT = 560  # kept for callers of the first version; the card height now fits its rows
ROW_H = 132  # one event row (the same height with or without the forecast line: one steady rhythm)
SUBTITLE = "High and medium impact, times in New York and UTC"
SOURCE_LINE = "Calendar: Forex Factory  \u00b7  New York time, UTC under it"
EMPTY_LINE = "No high or medium impact USD news today."
DETAIL_WORD = "#5C5C62"  # cards.DIM: the words "Forecast" and "Previous"
MORE_H = 64  # room for the "+N more" line
BOTTOM_ROOM = 150  # last row to the bottom edge, footer included
NEWS_LINE = "Expect faster moves around these times."

# alias -> (env var holding a custom emoji id, plain unicode fallback)
_logger = logging.getLogger("solidus.news")


def _log(log: Optional[Callable[[str], Any]], message: str) -> None:
    try:
        if log is not None:
            log(message)
        else:
            _logger.warning(message)
    except Exception:
        pass


def data_dir() -> Path:
    """Same rule as worker_fixed.DATA_DIR, read at call time."""
    return Path(os.environ.get("DATA_DIR") or "./data")


# ---- time helpers ----


def _aware_utc(now_utc: datetime) -> datetime:
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def ny_date(now_utc: datetime) -> date:
    """The New York calendar date of a moment (DST safe through zoneinfo)."""
    return _aware_utc(now_utc).astimezone(NY).date()


def week_start(day: date) -> date:
    """Sunday that starts the Forex Factory week holding this date."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def parse_when(value: Any) -> Optional[datetime]:
    """An event's 'date' field (ISO 8601 with offset) as an aware UTC datetime, or None."""
    try:
        when = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(
            tzinfo=NY
        )  # the feed always carries an offset; NY is its own zone if one is missing
    return when.astimezone(timezone.utc)


# ---- parsing and filtering ----


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split()).replace("—", "-").replace("–", "-")


def todays_events(week: Any, now_utc: datetime) -> list[dict[str, Any]]:
    """USD High and Medium events on today's New York date, sorted by time (High first at the same minute)."""
    today = ny_date(now_utc)
    rows: list[dict[str, Any]] = []
    if not isinstance(week, list):
        return rows
    for item in week:
        if not isinstance(item, dict):
            continue
        if _clean(item.get("country")).upper() != "USD":
            continue
        impact = _clean(item.get("impact")).capitalize()
        if impact not in KEEP_IMPACTS:
            continue
        when = parse_when(item.get("date"))
        if when is None:
            continue
        local = when.astimezone(NY)
        if local.date() != today:
            continue
        rows.append(
            {
                "title": _clean(item.get("title")) or "Untitled event",
                "impact": impact,
                "utc": when,
                "ny_time": local.strftime("%H:%M"),
                "utc_time": when.strftime("%H:%M"),
                "forecast": _clean(item.get("forecast")),
                "previous": _clean(item.get("previous")),
            }
        )
    rows.sort(key=lambda r: (r["utc"], KEEP_IMPACTS.index(r["impact"]), r["title"]))
    return rows


def date_label(day: date) -> str:
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b %Y')}"


# ---- fetch and cache ----


def _valid_week(data: Any) -> bool:
    return isinstance(data, list) and all(isinstance(item, dict) for item in data)


def _read_cache(path: Path, now_utc: datetime) -> Optional[list[dict[str, Any]]]:
    """The cached week when it is younger than 6 h and from the same Forex Factory week as now."""
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = float(blob["fetched_at"])
        events = blob["events"]
    except Exception:
        return None
    now_ts = _aware_utc(now_utc).timestamp()
    if not (0 <= now_ts - fetched_at < CACHE_MAX_AGE) or not _valid_week(events):
        return None
    fetched_week = week_start(ny_date(datetime.fromtimestamp(fetched_at, timezone.utc)))
    if fetched_week != week_start(ny_date(now_utc)):
        return None
    return events


def _write_cache(path: Path, events: list[dict[str, Any]], now_utc: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    blob = {"fetched_at": _aware_utc(now_utc).timestamp(), "url": FF_URL, "events": events}
    tmp.write_text(json.dumps(blob, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _download() -> list[dict[str, Any]]:
    request = urllib.request.Request(
        FF_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
        raw = response.read()
    data = json.loads(raw.decode("utf-8"))
    if not _valid_week(data):
        raise ValueError("calendar JSON is not a list of events")
    return data


async def fetch_week(
    now_utc: datetime, *, log: Optional[Callable[[str], Any]] = None, cache_path: Optional[Path] = None
) -> Optional[list[dict[str, Any]]]:
    """This week's calendar: the cache when fresh, else a download (10 s timeout, one retry). None on failure."""
    path = cache_path or data_dir() / CACHE_NAME
    cached = _read_cache(path, now_utc)
    if cached is not None:
        return cached
    last_error: Optional[BaseException] = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            events = await asyncio.to_thread(_download)
        except Exception as exc:
            last_error = exc
            if attempt + 1 < FETCH_ATTEMPTS:
                await asyncio.sleep(RETRY_PAUSE)
            continue
        try:
            _write_cache(path, events, now_utc)
        except Exception as exc:
            _log(log, f"[SOLIDUS NEWS] cache write failed: {type(exc).__name__}: {exc}")
        return events
    _log(log, f"[SOLIDUS NEWS] calendar fetch failed: {type(last_error).__name__}: {last_error}")
    return None


# ---- caption ----


def _utf16(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


class _Text:
    """Plain text plus Telethon entities, built piece by piece."""

    def __init__(self, registry: Any = None) -> None:
        self.text = ""
        self.entities: list[Any] = []
        self.registry = registry

    def add(self, piece: str, style: Optional[str] = None) -> None:
        if style and piece:
            from telethon.tl.types import MessageEntityBold, MessageEntityCode, MessageEntityItalic

            kind = {"b": MessageEntityBold, "i": MessageEntityItalic, "code": MessageEntityCode}[style]
            self.entities.append(kind(offset=_utf16(self.text), length=_utf16(piece)))
        self.text += piece

    def emoji(self, slot: str) -> None:
        text, entities = emoji.render(slot, _utf16(self.text))
        self.entities.extend(entities)
        self.text += text


def build_caption(events: list[dict[str, Any]], today: date, registry: Any = None) -> tuple[str, list[Any]]:
    """House-style caption: header, the high impact events with NY times, one news line, the disclaimer."""
    out = _Text(registry)
    out.emoji("NEWS")
    out.add(" ")
    out.add("USD NEWS TODAY", "b")
    out.add(" | " + date_label(today) + "\n")
    out.add("High and medium impact, New York time", "i")
    out.add("\n\n")
    highs = [e for e in events if e["impact"] == "High"]
    mediums = [e for e in events if e["impact"] == "Medium"]
    if not events:
        out.add("No high or medium impact USD news today.\n")
    else:
        listed = highs or mediums
        if not highs:
            out.add("No high impact USD news today. Medium impact:\n")
        for event in listed:
            out.emoji("HIGH" if event["impact"] == "High" else "MEDIUM")
            out.add(" ")
            out.add(event["ny_time"] + " NY", "code")
            out.add("  ")
            out.add(event["title"], "b")
            out.add("\n")
        if highs and mediums:
            count = len(mediums)
            out.add(f"Plus {count} medium impact event{'s' if count != 1 else ''} on the card.\n")
        out.add("\n")
        out.add(NEWS_LINE, "i")
        out.add("\n")
    out.add("\n")
    out.emoji("NOTE")
    out.add(" ")
    out.add(theme.DISCLAIMER, "b")
    out.add("\n")
    out.emoji("BRAND")
    out.add(" ")
    out.add(emoji.HANDLE, "b")
    return out.text, out.entities


# ---- card (v2: shared design system in cards.py) ----


def _details_runs(event: dict[str, Any], size: int = 0) -> list[tuple[str, str, bool]]:
    """'Forecast 0.2%   Previous 0.3%' as quiet runs; an empty value is left out, both empty gives []."""
    runs: list[tuple[str, str, bool]] = []
    for word, value in (("Forecast", event.get("forecast")), ("Previous", event.get("previous"))):
        if not value:
            continue
        if runs:
            runs.append(("     ", theme.MUTED, False))
        runs.append((word + "  ", DETAIL_WORD, False))
        runs.append((str(value), theme.MUTED, False))
    return runs


# row metrics: (row height, time size, name size, details size)
ROOMY = (ROW_H, 56, 40, 26)
COMPACT = (110, 48, 36, 24)


def _layout(events: list[dict[str, Any]], first_top: int) -> tuple[tuple[int, ...], int, int]:
    """(metrics, rows shown, bottom y of the last shown row): roomy rows when they all fit in HEIGHT,
    compact rows otherwise, and "+N more" for what still does not fit."""
    for metrics in (ROOMY, COMPACT):
        y, count, h = first_top, 0, metrics[0]
        for index in range(len(events)):
            rest = len(events) - index - 1
            if y + h + (MORE_H if rest else 0) + BOTTOM_ROOM > HEIGHT:
                break
            y, count = y + h, count + 1
        if count == len(events) or metrics is COMPACT:
            if count == 0:  # nothing fits (cannot happen at these sizes): show the first row anyway
                count, y = 1, first_top + metrics[0]
            return metrics, count, y
    raise AssertionError("unreachable")


def render_card(events: list[dict[str, Any]], today: date) -> bytes:
    """The news card as PNG bytes. Raises if Pillow is missing (build_news catches and posts text only).

    Top bar (wordmark, date), a small caps label, then one row per event: the New York time large with the
    UTC time small and muted under it (shown once for events at the same time), a red dot (filled High,
    hollow Medium), the event name and, when the feed has them, forecast and previous as one muted line.
    No table header, no legend; the height fits the rows (at most HEIGHT; compact rows, then "+N more",
    when they do not fit). An empty day is one centred sentence on a small card."""
    from telegram_worker.solidus import cards

    left, right = cards.MARGIN, WIDTH - cards.MARGIN
    if not events:
        img = cards.new_canvas(WIDTH, EMPTY_HEIGHT)
        cards.draw_topbar(img, f"USD news  \u00b7  {date_label(today)}")
        mid = (cards.TOP_Y + 40 + EMPTY_HEIGHT - cards.FOOTER_FROM_BOTTOM - 20) // 2
        cards.draw_text(
            img, (WIDTH // 2, mid), EMPTY_LINE, size=cards.LEAD, anchor="mm", max_width=right - left
        )
        cards.draw_footer(img, SOURCE_LINE)
        return cards.to_png(img)

    label_y = 214
    first_top = label_y + 56
    (row_h, time_size, name_size, detail_size), count, end = _layout(events, first_top)
    shown = events[:count]
    hidden = len(events) - count
    height = min(HEIGHT, end + (MORE_H if hidden else 0) + BOTTOM_ROOM)

    img = cards.new_canvas(WIDTH, height)
    cards.draw_topbar(img, date_label(today))
    cards.draw_caps(img, (left, label_y), "USD news today")

    time_x, dot_x, name_x = left, left + 262, left + 300
    top = first_top
    previous_time = None
    for index, event in enumerate(shown):
        details = _details_runs(event)
        name_base = top + round(name_size * 1.45)
        new_time = event["ny_time"] != previous_time
        if index:  # events at the same time share the time column: their rule starts at the name
            cards.hairline(img, top, left if new_time else name_x)
        if new_time:
            cards.draw_text(
                img, (time_x, name_base), event["ny_time"], size=time_size, bold=True, anchor="ls"
            )
            cards.draw_text(
                img,
                (time_x + 2, name_base + detail_size + 14),
                f"{event['utc_time']} UTC",
                size=cards.META,
                fill=theme.MUTED,
                anchor="ls",
            )
        previous_time = event["ny_time"]
        cards.dot(img, dot_x, name_base - name_size * 0.36, 9, filled=event["impact"] == "High")
        title = cards.clip_text(event["title"], name_size, right - name_x)  # one size for every row
        cards.draw_text(img, (name_x, name_base), title, size=name_size, anchor="ls")
        if details:
            cards.draw_runs(img, (name_x, name_base + detail_size + 16), details, size=detail_size)
        top += row_h
    if hidden:
        cards.draw_text(
            img,
            (name_x, top + MORE_H // 2),
            f"+{hidden} more",
            size=cards.SMALL,
            fill=theme.MUTED,
            anchor="lm",
        )

    cards.draw_footer(img, SOURCE_LINE)
    return cards.to_png(img)


# ---- entry ----


async def build_news(
    now_utc: datetime,
    *,
    registry: Any = None,
    log: Optional[Callable[[str], Any]] = None,
    cache_path: Optional[Path] = None,
) -> Optional[Post]:
    """Today's news post, or None when the calendar cannot be read. Never raises."""
    try:
        week = await fetch_week(now_utc, log=log, cache_path=cache_path)
        if week is None:
            return None
        today = ny_date(now_utc)
        events = todays_events(week, now_utc)
        text, entities = build_caption(events, today, registry)
        image: Optional[bytes] = None
        try:
            image = await asyncio.to_thread(render_card, events, today)
        except Exception as exc:
            _log(log, f"[SOLIDUS NEWS] card render failed, text only: {type(exc).__name__}: {exc}")
        name = f"news-{today.isoformat()}" + ("" if events else "-empty")
        return Post(text=text, entities=entities, image_png=image, name=name)
    except Exception as exc:
        _log(log, f"[SOLIDUS NEWS] build failed: {type(exc).__name__}: {exc}")
        return None
