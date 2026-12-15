"""Desk notices for the Solidus channel: session opens and the weekly recap.

Every line is built from facts only: the engine's name and market, and numbers read from the ledger.
No people, staff, analysts, member counts or human decisions appear anywhere; the voice is the brand
as one desk ("Solidus Signal Engine"). Emoji come from emoji.py.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Iterable, Optional

from telegram_worker.solidus import config, emoji, theme
from telegram_worker.solidus.types import Post

RESULTS_LABEL = "Engine results, all signals counted"
SESSIONS = {"london": "LONDON", "new_york": "NEW YORK", "newyork": "NEW YORK", "ny": "NEW YORK"}
# Neutral closing lines, one picked by date so the notice does not read identical every day.
CLOSING_LINES = (
    "Signals post here as soon as the engine prints them.",
    "Every update follows under its own signal post.",
    "Entry, targets and stop post here the moment the engine prints a signal.",
    "Fills, targets and stops are posted as replies to each signal.",
)

_MARKUP_RE = re.compile(r"(\*\*|__|\{[A-Z]+\})")


def _utf16_len(value: str) -> int:
    return len((value or "").encode("utf-16-le")) // 2


def _entity_classes() -> dict[str, Any]:
    from telethon.tl.types import MessageEntityBold, MessageEntityItalic

    return {"**": MessageEntityBold, "__": MessageEntityItalic}


def render_markup(markup: str) -> tuple[str, list[Any]]:
    """**bold**, __italic__ and {SLOT} emoji markup -> (plain text, Telethon entities with UTF-16 offsets)."""
    marks = _entity_classes()
    parts: list[str] = []
    entities: list[Any] = []
    open_marks: dict[str, int] = {}
    offset = 0
    for token in _MARKUP_RE.split(markup):
        if not token:
            continue
        if token in marks:
            if token in open_marks:
                start = open_marks.pop(token)
                if offset > start:
                    entities.append(marks[token](offset=start, length=offset - start))
            else:
                open_marks[token] = offset
            continue
        if token.startswith("{"):
            token, emoji_entities = emoji.render(token[1:-1], offset)
            entities.extend(emoji_entities)
        parts.append(token)
        offset += _utf16_len(token)
    entities.sort(key=lambda entity: int(getattr(entity, "offset", 0)))
    return "".join(parts), entities


def _disclaimer() -> str:
    return f"{{NOTE}} **{theme.DISCLAIMER}**\n{emoji.BRAND_LINE}"


def _utc(now_utc: dt.datetime) -> dt.datetime:
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=dt.timezone.utc)
    return now_utc.astimezone(dt.timezone.utc)


def _rows(value: Optional[Iterable[Any]]) -> list[Any]:
    return list(value or [])


def _sig(row: Any) -> Any:
    return getattr(row, "signal", None)


def _price(value: Any) -> str:
    try:
        return f"{float(value):.3f}"
    except (TypeError, ValueError):
        return "?"


def _pips(value: float) -> str:
    return f"{value:+.1f}"


def _r(value: float) -> str:
    return f"{value:+.2f}R"


def closing_line(day: dt.date, session: str = "") -> str:
    """The closing line for this date (and session), so consecutive notices differ."""
    shift = 1 if SESSIONS.get(session, "") == "NEW YORK" else 0
    return CLOSING_LINES[(day.toordinal() + shift) % len(CLOSING_LINES)]


def _trade_line(row: Any) -> str:
    sig = _sig(row)
    side = getattr(sig, "side", "?")
    return f"{side} from {_price(getattr(sig, 'entry', None))}"


def build_session_open(now_utc: dt.datetime, ledger: Any, session: str) -> Optional[Post]:
    """'LONDON SESSION OPEN' / 'NEW YORK SESSION OPEN' notice with today's ledger facts."""
    key = (session or "").strip().lower().replace(" ", "_")
    label = SESSIONS.get(key)
    if label is None or ledger is None:
        return None
    now = _utc(now_utc)
    today = _rows(ledger.day(now.date()))
    open_rows = _rows(ledger.open_trades())
    pending = [row for row in today if getattr(row, "state", "") == "pending"]

    lines = [f"{{SESSION}} **{label} SESSION OPEN**", ""]
    if not today and not open_rows:
        lines.append("No signals yet today.")
    else:
        lines.append(f"**Signals today:** {len(today)}")
        lines.append(f"**Open trades:** {len(open_rows)}")
        for row in open_rows:
            lines.append(f"  {_trade_line(row)}")
        if pending:
            lines.append(f"**Pending orders:** {len(pending)}")
            for row in pending:
                sig = _sig(row)
                lines.append(f"  {getattr(sig, 'side', '?')} LIMIT at {_price(getattr(sig, 'entry', None))}")
    lines += ["", closing_line(now.date(), key), "", _disclaimer()]
    text, entities = render_markup("\n".join(lines))
    return Post(text=text, entities=entities, name=f"session_{label.lower().replace(' ', '_')}")


def _filled(row: Any) -> bool:
    state = getattr(row, "state", "")
    return getattr(row, "filled_at", None) is not None or state in ("open", "tp1", "tp2", "tp3", "stopped")


def _tp(row: Any) -> int:
    try:
        return int(getattr(row, "tp_hit", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _still_open(row: Any) -> bool:
    """Filled and still running, including after TP1 or TP2 (no stop, close, TP3 or cancel yet)."""
    state = getattr(row, "state", "")
    return state in ("open", "tp1", "tp2") and not bool(getattr(row, "stopped", False))


def _week_range(monday: dt.date) -> str:
    friday = monday + dt.timedelta(days=4)
    if monday.month == friday.month:
        return f"{monday.day} to {friday.day} {friday.strftime('%b %Y')}"
    if monday.year == friday.year:
        return f"{monday.day} {monday.strftime('%b')} to {friday.day} {friday.strftime('%b %Y')}"
    return f"{monday.day} {monday.strftime('%b %Y')} to {friday.day} {friday.strftime('%b %Y')}"


def _result_text(row: Any) -> str:
    pips = getattr(row, "result_pips", None)
    r = getattr(row, "result_r", None)
    bits = []
    if pips is not None:
        bits.append(f"{_pips(float(pips))} pips")
    if r is not None:
        bits.append(f"({_r(float(r))})" if bits else _r(float(r)))
    return f"{_trade_line(row)}, {' '.join(bits)}"


def build_week_recap(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    """Text recap of this UTC week (Monday to Friday) from ledger.week, every signal counted."""
    if ledger is None:
        return None
    now = _utc(now_utc)
    monday = now.date() - dt.timedelta(days=now.weekday())
    rows = _rows(ledger.week(monday))

    lines = [f"{{WEEK}} **WEEK RECAP · {config.SYMBOL} 3m**", f"__{RESULTS_LABEL}__", _week_range(monday), ""]
    if not rows:
        lines.append("The engine printed no signals this week.")
    else:
        filled = [row for row in rows if _filled(row)]
        reached = [row for row in rows if _tp(row) >= 1]
        stopped = [row for row in rows if bool(getattr(row, "stopped", False)) and _tp(row) == 0]
        still_open = [row for row in rows if _still_open(row)]
        cancelled = [row for row in rows if getattr(row, "state", "") == "cancelled"]
        results = [row for row in rows if getattr(row, "result_pips", None) is not None]
        lines += [
            f"**Signals:** {len(rows)}",
            f"**Filled:** {len(filled)}",
            f"**Reached TP1 or better:** {len(reached)}",
            f"**Stopped:** {len(stopped)}",
        ]
        if still_open:
            lines.append(f"**Still open:** {len(still_open)}")
        if cancelled:
            lines.append(f"**Cancelled:** {len(cancelled)}")
        if results:
            net_pips = sum(float(row.result_pips) for row in results)
            r_values = [float(row.result_r) for row in results if getattr(row, "result_r", None) is not None]
            lines += ["", f"**Net pips:** {_pips(net_pips)}"]
            if r_values:
                lines.append(f"**Net R:** {_r(sum(r_values))}")

            # Best = the largest gain in pips, worst = the largest loss in pips (each only if there is one).
            gains = [row for row in results if float(row.result_pips) > 0]
            losses = [row for row in results if float(row.result_pips) < 0]
            if gains or losses:
                lines.append("")
            if gains:
                best = max(gains, key=lambda row: float(row.result_pips))
                lines.append(f"**Best trade:** {_result_text(best)}")
            if losses:
                worst = min(losses, key=lambda row: float(row.result_pips))
                lines.append(f"**Worst trade:** {_result_text(worst)}")
    lines += ["", _disclaimer()]
    text, entities = render_markup("\n".join(lines))
    return Post(text=text, entities=entities, name="week_recap")
