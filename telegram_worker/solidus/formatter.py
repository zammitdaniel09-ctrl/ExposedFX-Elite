"""Solidus alert parser and the red and black Exposed VIP house formatter.

parse_alert(text) reads the raw alert kinds the Solidus Signal Engine (Pine, f_msg* in
solidus_signal_engine.pine) posts into the intake chat: signal, fill, TP1/TP2/TP3 hit, SL hit, cancel and
the optional "TRADE CLOSED" (remaining position stopped after TP1 or TP2, Update(kind="close", price=sl)).
Anything else, including a text without a valid "Ref: <13 digits><B|S>", is None.

format_signal / format_update copy the house layouts pinned in tests/test_samgtrades_house_style.py
(bold labels, tap-to-copy prices as Code entities, italic update notes, the bold disclaimer) with the
animated red and black emoji set of emoji.py and the channel link as the last line. The `registry`
argument is accepted for the relay and not used: Solidus has its own emoji set.
Nothing here raises into the worker.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Union

from telethon.tl.types import MessageEntityBold, MessageEntityCode, MessageEntityItalic

from telegram_worker.solidus import emoji
from telegram_worker.solidus.theme import DISCLAIMER
from telegram_worker.solidus.types import Formatted, Signal, Update

log = logging.getLogger("solidus.formatter")

_UPDATE_HEADS = {
    "fill": ("FILL", "ZONE TRIGGERED/ACTIVATED", "Order filled · trade is live"),
    "tp1": ("HIT", "TP1 HIT", "Secure partials · consider SL to breakeven"),
    "tp2": ("HIT", "TP2 HIT", "Runner continues toward TP3"),
    "tp3": ("TROPHY", "TP3 HIT", "Final target reached · trade closed"),
    "sl": ("STOP", "SL HIT", "Trade closed · on to the next"),
    "cancel": ("CANCEL", "TRADE CANCELLED", "Setup no longer valid"),
    "close": ("CLOSED", "TRADE CLOSED", "Stopped after a target · result stays at the target reached"),
}

_MARKS = {"**": MessageEntityBold, "__": MessageEntityItalic, "`": MessageEntityCode}
_MARKUP_RE = re.compile(r"(\*\*|__|`|\{\w+\})")

# ---------------------------------------------------------------- parsing
_NUM = r"\d+(?:\.\d+)?"
_DASH = r"[—–-]"
_REF_RE = re.compile(r"^\U0001f511?\s*Ref:\s*(\d{13}[BS])$", re.MULTILINE)
_SIGNAL_RE = re.compile(
    r"^\U0001f3af\s*SIGNAL ALERT\n"
    rf"(?P<side>BUY|SELL) LIMIT\s*{_DASH}\s*(?P<symbol>[A-Z0-9._:]+)\n\n"
    r"\U0001f4ca\s*Timeframe:\s*(?P<tf>\w+)\n\n"
    rf"\U0001f4b0\s*Entry:\s*(?P<entry>{_NUM})\n"
    rf"\U0001f6d1\s*SL:\s*(?P<sl>{_NUM})\s*\((?P<slp>{_NUM}) pips\)\n\n"
    rf"✅\s*TP1:\s*(?P<tp1>{_NUM})\s*\((?P<p1>{_NUM}) pips,\s*(?P<r1>{_NUM})R\)\n"
    rf"✅\s*TP2:\s*(?P<tp2>{_NUM})\s*\((?P<p2>{_NUM}) pips,\s*(?P<r2>{_NUM})R\)\n"
    rf"✅\s*TP3:\s*(?P<tp3>{_NUM})\s*\((?P<p3>{_NUM}) pips,\s*(?P<r3>{_NUM})R\)\n"
)
_FILL_RE = re.compile(
    rf"^✅\s*ZONE ACTIVE\s*{_DASH}\s*[A-Z0-9._:]+ (?P<side>BUY|SELL)\n\n"
    rf"Filled at (?P<price>{_NUM})\. Tracking has started\.\n"
)
_TP_RE = re.compile(
    rf"^✅\s*TP(?P<n>[123]) HIT\s*{_DASH}\s*[A-Z0-9._:]+\n\n"
    rf"(?:Take Profit|Final target) reached at (?P<price>{_NUM})\s*\(\+(?P<pips>{_NUM}) pips\)\n"
)
_SL_RE = re.compile(
    rf"^\U0001f6d1\s*SL HIT\s*{_DASH}\s*[A-Z0-9._:]+\n\n"
    rf"Stop Loss reached at (?P<price>{_NUM})\s*\(-(?P<pips>{_NUM}) pips\)\n"
)
_CANCEL_RE = re.compile(
    rf"^\U0001f6ab\s*CANCELLED\s*{_DASH}\s*[A-Z0-9._:]+ (?P<side>BUY|SELL)\n\n"
    rf"Level (?P<price>{_NUM}) is no longer valid\b"
)
_CLOSE_RE = re.compile(
    rf"^\u23f9\s*TRADE CLOSED\s*{_DASH}\s*[A-Z0-9._:]+\n\n"
    rf"Remaining position stopped at (?P<price>{_NUM}) after TP(?P<n>[12])\.\n"
)


def _clean(text: str) -> str:
    """Trailing spaces per line, CRLF and variation selectors are the only drift tolerated."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("️", "")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _side_of(ref: str) -> str:
    return "BUY" if ref.endswith("B") else "SELL"


def _parse(text: str) -> Union[Signal, Update, None]:
    raw = _clean(text)
    refs = _REF_RE.findall(raw)
    if len(refs) != 1 or not raw.endswith(refs[0]):
        return None
    ref = refs[0]

    m = _SIGNAL_RE.match(raw)
    if m:
        if m["side"] != _side_of(ref):
            return None
        return Signal(
            ref=ref,
            side=m["side"],
            symbol=m["symbol"],
            timeframe=m["tf"],
            entry=float(m["entry"]),
            sl=float(m["sl"]),
            tp1=float(m["tp1"]),
            tp2=float(m["tp2"]),
            tp3=float(m["tp3"]),
            sl_pips=float(m["slp"]),
            tp_pips=(float(m["p1"]), float(m["p2"]), float(m["p3"])),
            tp_rr=(float(m["r1"]), float(m["r2"]), float(m["r3"])),
        )
    m = _FILL_RE.match(raw)
    if m:
        return Update(ref=ref, kind="fill", price=float(m["price"])) if m["side"] == _side_of(ref) else None
    m = _TP_RE.match(raw)
    if m:
        return Update(ref=ref, kind=f"tp{m['n']}", price=float(m["price"]), pips=float(m["pips"]))
    m = _SL_RE.match(raw)
    if m:
        return Update(ref=ref, kind="sl", price=float(m["price"]), pips=-float(m["pips"]))
    m = _CANCEL_RE.match(raw)
    if m:
        return Update(ref=ref, kind="cancel", price=float(m["price"])) if m["side"] == _side_of(ref) else None
    m = _CLOSE_RE.match(raw)
    if m:
        return Update(ref=ref, kind="close", price=float(m["price"]))
    return None


def close_after_tp(text: str) -> Optional[int]:
    """The target number (1 or 2) a "TRADE CLOSED" alert names, or None for any other text."""
    try:
        raw = _clean(text)
        m = _CLOSE_RE.match(raw)
        return int(m["n"]) if m and isinstance(_parse(raw), Update) else None
    except Exception:
        return None


def parse_alert(text: str) -> Union[Signal, Update, None]:
    """A raw engine alert -> Signal | Update, or None for anything else. Never raises."""
    try:
        return _parse(text)
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("[SOLIDUS FORMAT] parse failed: %r", exc)
        return None


# ---------------------------------------------------------------- rendering
def _utf16_len(value: str) -> int:
    return len((value or "").encode("utf-16-le")) // 2


def _render_markup(registry: Any, markup: str) -> tuple[str, list[Any]]:
    """**bold**, __italic__, `code` and {SLOT} emoji markup -> (text, entities with UTF-16 offsets).
    Same approach as samgtrades_house_formatter._render_markup (copied, so no production import).
    """
    parts: list[str] = []
    entities: list[Any] = []
    open_marks: dict[str, int] = {}
    offset = 0
    for token in _MARKUP_RE.split(markup):
        if not token:
            continue
        if token in _MARKS:
            if token in open_marks:
                start = open_marks.pop(token)
                if offset > start:
                    entities.append(_MARKS[token](offset=start, length=offset - start))
            else:
                open_marks[token] = offset
            continue
        if token.startswith("{"):
            text, emoji_entities = emoji.render(token[1:-1], offset)
            entities.extend(emoji_entities)
        else:
            text = token
        parts.append(text)
        offset += _utf16_len(text)
    entities.sort(key=lambda entity: int(getattr(entity, "offset", 0)))
    return "".join(parts), entities


def _px(value: float) -> str:
    return f"{value:.3f}"


def _pips(value: float) -> str:
    text = f"{abs(value):.1f}"
    return text[:-2] if text.endswith(".0") else text


def _rr(value: Optional[float], signed: bool = True) -> Optional[str]:
    """Same display rule as the house formatter: 2 decimals max, at least one (0.75, 1.5, 3.0)."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite():
        return None
    text = f"{number.quantize(Decimal('0.01')):.2f}".rstrip("0").rstrip(".")
    if "." not in text:
        text += ".0"
    return f"+{text} RR" if signed and number > 0 else f"{text} RR"


def _signal_markup(sig: Signal) -> str:
    lines = [f"{{SIGNAL}} **{sig.symbol} {sig.side} LIMIT**", ""]
    lines += [f"{{ENTRY}} **ENTRY** = `{_px(sig.entry)}`", ""]
    for idx, (price, rr) in enumerate(zip((sig.tp1, sig.tp2, sig.tp3), sig.tp_rr), 1):
        lines.append(f"{{TICK}} **TP{idx}** = `{_px(price)}` ({_rr(rr) or 'RR N/A'})")
    lines += [
        "",
        f"{{STOP}} **SL** = `{_px(sig.sl)}` (-1.0 RR)",
        "",
        f"{{NOTE}} **{DISCLAIMER}**",
        emoji.BRAND_LINE,
    ]
    return "\n".join(lines)


def _update_markup(upd: Update, parent: Optional[Signal], after_tp: Optional[int] = None) -> str:
    slot, head, tip = _UPDATE_HEADS[upd.kind]
    if upd.kind == "close" and after_tp in (1, 2, 3):
        tip = f"Stopped after TP{after_tp} · result stays TP{after_tp}"
    markup = f"{{{slot}}} **{head}**"
    if upd.kind in ("tp1", "tp2", "tp3", "sl") and upd.pips is not None:
        sign = "-" if upd.kind == "sl" else "+"
        markup += f" — `{sign}{_pips(upd.pips)} PIPS`"
    rr_text = None
    if parent is not None and parent.ref == upd.ref:
        if upd.kind == "sl":
            rr_text = "-1.0 RR"
        elif upd.kind in ("tp1", "tp2", "tp3"):
            index = int(upd.kind[2]) - 1
            rr_text = _rr(parent.tp_rr[index]) if index < len(parent.tp_rr) else None
    if rr_text:
        markup += f" ({rr_text})"
    return markup + f"\n__{tip}__\n\n{emoji.BRAND_LINE}"


def format_signal(sig: Signal, *, registry: Any = None) -> Formatted:
    """A parsed Signal in the red and black house style. Never raises (plain emoji on any error)."""
    try:
        text, entities = _render_markup(registry, _signal_markup(sig))
    except Exception as exc:
        log.warning("[SOLIDUS FORMAT] signal render failed, plain emoji used: %r", exc)
        try:
            text, entities = _render_markup(None, _signal_markup(sig))
        except Exception:
            text, entities = (f"SIGNAL · Ref {getattr(sig, 'ref', '?')}\n\n{DISCLAIMER}", [])
    return Formatted(kind="signal", text=text, entities=entities, signal=sig)


def format_update(
    upd: Update, parent: Optional[Signal] = None, *, registry: Any = None, after_tp: Optional[int] = None
) -> Formatted:
    """A parsed Update; RR comes from the parent Signal (same Ref) when given, else it is omitted.
    after_tp: for a "close", the target the trade reached before its stop (the italic line names it).
    """
    try:
        text, entities = _render_markup(registry, _update_markup(upd, parent, after_tp))
    except Exception as exc:
        log.warning("[SOLIDUS FORMAT] update render failed, plain emoji used: %r", exc)
        try:
            text, entities = _render_markup(None, _update_markup(upd, parent, after_tp))
        except Exception:
            text, entities = f"{(upd.kind or 'update').upper()} · Ref {upd.ref}", []
    return Formatted(kind="update", text=text, entities=entities, signal=parent, update=upd)
