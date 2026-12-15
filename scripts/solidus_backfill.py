"""Build the Solidus channel backfill: the engine's last 10 signals with their outcomes (engine history).

Reads the backfill JSON written by C:/Users/zammi/Projects/samg-replica/telegram/make_backfill.py (theoretical
Solidus Signal Engine output on OANDA candles, never trades called live) and builds the exact posts, in order:

  1. an opening note saying what these posts are;
  2. per signal: the signal post (chart rendered from the CSV candles as they stood at signal time, plus the
     house-style caption from telegram_worker.solidus.formatter), then each lifecycle update the engine sends
     as a reply to it. The silent stop after TP1/TP2 sends no message, as live;
  3. a closing summary card (PNG) with the plain totals by the spec's result convention as its caption.

The script sends nothing. Modes (any combination):
  --preview DIR      every post as NNN.png / NNN.txt plus DIR/index.md
  --emit-json FILE   a send plan: ordered list of {index, name, kind, ref, at, reply_to, text, entities, image_png_b64}
                     where entities are {type, offset, length, extra} (type is the Telethon class name) and reply_to
                     is the index of the post to reply to (or null)
  --ledger PATH      record the 10 signals and their updates in a Ledger with source="backfill" (dest_msg_id None;
                     the silent stop after a target is recorded as an "sl" update so the trade is not left open).
                     Refused for a file named solidus_ledger.sqlite3 (the live ledger's name) unless
                     --allow-live-ledger is given; the live day, week and open-trade views leave backfill rows out.

Run from the repo root:
  python scripts/solidus_backfill.py --preview docs/solidus_previews/backfill
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import datetime as dt
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telethon.tl.types import MessageEntityBold, MessageEntityItalic  # noqa: E402

from telegram_worker.solidus import cards, chart, emoji, formatter, theme  # noqa: E402
from telegram_worker.solidus.ledger import FILE_NAME as LIVE_LEDGER_NAME  # noqa: E402
from telegram_worker.solidus.ledger import Ledger, TradeRow, build_row  # noqa: E402
from telegram_worker.solidus.types import Post, Signal, Update  # noqa: E402

REPLICA = Path("C:/Users/zammi/Projects/samg-replica")
DEFAULT_JSON = REPLICA / "telegram" / "backfill.json"
DEFAULT_DATA = REPLICA / "data"
CHART_TFS = ("1", "3", "5", "15", "60")  # the timeframes the live chart fetches
CHART_BARS = 300  # closed candles per timeframe handed to the chart
OPENING_NOTE = (
    "Engine history: the last 10 signals the Solidus Signal Engine produced before this channel went live, "
    "with their outcomes. These are theoretical engine results on OANDA candles, not live trades taken here."
)
BRAND_PARTS = (("\n", None), ("BRAND", "e"), (" ", None), (emoji.HANDLE, "b"))
UPDATE_KINDS = ("fill", "tp1", "tp2", "tp3", "sl", "cancel")

Candles = dict[str, list[list[float]]]
Renderer = Callable[[Signal, Candles], Optional[bytes]]


@dataclass(frozen=True)
class PlanItem:
    """One post of the backfill, in send order."""

    post: Post
    kind: str  # "opening" | "signal" | "update" | "summary"
    ref: Optional[str] = None
    at: Optional[float] = None  # engine time of the event (epoch seconds, 3m bar close)
    reply_to: Optional[int] = None  # index in the plan of the post this one replies to


# ---------------------------------------------------------------- data


def load_backfill(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf8") as handle:
        return json.load(handle)


def signal_of(item: dict[str, Any]) -> Signal:
    return Signal(
        ref=str(item["ref"]),
        side=str(item["side"]),
        symbol=str(item.get("symbol") or "XAUUSD"),
        timeframe=str(item.get("timeframe") or "3"),
        entry=float(item["entry"]),
        sl=float(item["sl"]),
        tp1=float(item["tp1"]),
        tp2=float(item["tp2"]),
        tp3=float(item["tp3"]),
        sl_pips=float(item["sl_pips"]),
        tp_pips=tuple(float(x) for x in item["tp_pips"]),  # type: ignore[arg-type]
        tp_rr=tuple(float(x) for x in item["tp_rr"]),  # type: ignore[arg-type]
    )


def update_of(ref: str, event: dict[str, Any]) -> Update:
    """An event of the JSON as an Update; the silent stop becomes kind "sl"."""
    kind = "sl" if event["kind"] == "stop_silent" else str(event["kind"])
    price = event.get("price")
    pips = event.get("pips")
    return Update(
        ref=ref,
        kind=kind,
        price=None if price is None else float(price),
        pips=None if pips is None else float(pips),
    )


def trade_row(item: dict[str, Any]) -> TradeRow:
    """The signal folded with every event (silent stop included) by the ledger's own result convention."""
    sig = signal_of(item)
    updates: dict[str, tuple[Optional[float], Optional[float], float]] = {}
    for event in item["events"]:
        upd = update_of(sig.ref, event)
        updates.setdefault(upd.kind, (upd.price, upd.pips, float(event["time"])))
    return build_row(sig, float(item["signal_time"]), updates)


def load_candles(data_dir: Path, tfs: Sequence[str] = CHART_TFS) -> Candles:
    out: Candles = {}
    for tf in tfs:
        path = data_dir / f"oanda_xauusd_{tf}m.csv"
        if not path.exists():
            continue
        with open(path, encoding="utf8") as handle:
            out[tf] = [
                [float(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])]
                for r in csv.DictReader(handle)
            ]
    return out


def bars_at(candles: Candles, at: float, keep: int = CHART_BARS) -> Candles:
    """Only the candles already closed at `at` (open + timeframe <= at), the last `keep` of each timeframe."""
    out: Candles = {}
    for tf, rows in candles.items():
        span = int(tf) * 60
        closed = [r for r in rows if r[0] + span <= at]
        if closed:
            out[tf] = closed[-keep:]
    return out


# ---------------------------------------------------------------- text helpers


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def compose(parts: Sequence[tuple[str, Optional[str]]]) -> tuple[str, list[Any]]:
    """Join (text, style) parts; style "b" bold, "i" italic, "e" an emoji.py slot, None plain (UTF-16)."""
    kinds = {"b": MessageEntityBold, "i": MessageEntityItalic}
    text, entities, offset = "", [], 0
    for piece, style in parts:
        if style == "e":
            piece, found = emoji.render(piece, offset)
            entities.extend(found)
        elif style and piece:
            entities.append(kinds[style](offset=offset, length=utf16_len(piece)))
        text += piece
        offset += utf16_len(piece)
    return text, entities


def pips_text(value: Optional[float]) -> str:
    if value is None:
        return "-"
    body = f"{abs(value):.1f}"
    body = body[:-2] if body.endswith(".0") else body
    return ("+" if value > 0 else "-" if value < 0 else "") + body


def r_text(value: Optional[float]) -> str:
    if value is None:
        return "-"
    body = f"{abs(value):.2f}".rstrip("0")
    body = body + "0" if body.endswith(".") else body
    return ("+" if value > 0 else "-" if value < 0 else "") + body + "R"


def outcome_text(row: TradeRow) -> str:
    if row.state == "tp3":
        return "TP3"
    if row.state in ("tp1", "tp2"):
        return f"TP{row.tp_hit} then stopped" if row.stopped else f"TP{row.tp_hit}, still open"
    return {"stopped": "Stopped", "cancelled": "Cancelled before fill"}.get(row.state, row.state)


# ---------------------------------------------------------------- summary


def totals(rows: Sequence[TradeRow]) -> dict[str, Any]:
    scored = [r for r in rows if r.result_r is not None]
    return {
        "signals": len(rows),
        "filled": sum(r.filled_at is not None for r in rows),
        "cancelled_before_fill": sum(r.state == "cancelled" for r in rows),
        "tp3": sum(r.state == "tp3" for r in rows),
        "tp2_then_stopped": sum(r.state == "tp2" and r.stopped for r in rows),
        "tp1_then_stopped": sum(r.state == "tp1" and r.stopped for r in rows),
        "stopped": sum(r.state == "stopped" for r in rows),
        "net_pips": round(sum(r.result_pips or 0.0 for r in scored), 1),
        "net_r": round(sum(r.result_r or 0.0 for r in scored), 2),
    }


def summary_text(tot: dict[str, Any]) -> tuple[str, list[Any]]:
    reached = [f"TP3: {tot['tp3']}"]
    if tot["tp2_then_stopped"]:
        reached.append(f"TP2 then stopped: {tot['tp2_then_stopped']}")
    if tot["tp1_then_stopped"]:
        reached.append(f"TP1 then stopped: {tot['tp1_then_stopped']}")
    reached.append(f"stopped before a target: {tot['stopped']}")
    return compose(
        [
            ("RESULTS", "e"),
            (" ", None),
            ("ENGINE HISTORY SUMMARY", "b"),
            ("\n", None),
            ("Theoretical Solidus Signal Engine results on OANDA candles, not live trades", "i"),
            ("\n\n", None),
            (
                f"Signals: {tot['signals']} · filled {tot['filled']} · cancelled before fill "
                f"{tot['cancelled_before_fill']}\n",
                None,
            ),
            (" · ".join(reached) + "\n", None),
            ("TROPHY", "e"),
            (" ", None),
            (f"Net: {r_text(tot['net_r'])} ({pips_text(tot['net_pips'])} pips)", "b"),
            ("\n\n", None),
            (
                "Result = the furthest target reached (TP1 0.75R, TP2 1.5R, TP3 the signal's own R); a stop "
                "before any target is -1R; cancelled signals have no result.",
                "i",
            ),
            ("\n\n", None),
            ("NOTE", "e"),
            (" ", None),
            (theme.DISCLAIMER, "b"),
            *BRAND_PARTS,
        ]
    )


def summary_card(rows: Sequence[TradeRow], tot: dict[str, Any]) -> Optional[bytes]:
    """The closing card: one row per signal and the totals. None if drawing fails."""
    try:
        img = cards.new_canvas()
        last = max((r.closed_at or r.posted_at) for r in rows) if rows else None
        day = dt.datetime.fromtimestamp(last, dt.timezone.utc) if last else None
        sub = "Theoretical engine results on OANDA candles, not live trades"
        if day:
            sub += f"  ·  {day.day} {day:%b %Y}"
        y = cards.draw_header(img, f"Engine history: last {len(rows)} signals", sub)
        body = []
        for r in rows:
            t = dt.datetime.fromtimestamp(r.posted_at, dt.timezone.utc)
            loss = r.result_r is not None and r.result_r < 0
            dim = r.result_r is None
            colour = theme.RED if loss else (theme.MUTED if dim else theme.INK)
            body.append(
                [
                    f"{t.day} {t:%b %H:%M}",
                    r.signal.side,
                    chart.price(r.signal.symbol, r.signal.entry),
                    (outcome_text(r), colour),
                    (pips_text(r.result_pips), colour),
                    (r_text(r.result_r), colour),
                ]
            )
        y = cards.draw_table(
            img, y + 6, ["Time UTC", "Side", "Entry", "Outcome", "Pips", "R"], body, row_h=64, size=28
        )
        line = (
            f"Filled {tot['filled']} of {tot['signals']}  ·  TP3 {tot['tp3']}  ·  "
            f"TP2 then stopped {tot['tp2_then_stopped']}  ·  Stopped {tot['stopped']}  ·  "
            f"Net {r_text(tot['net_r'])}  ({pips_text(tot['net_pips'])} pips)"
        )
        cards.draw_text(
            img, (cards.MARGIN, y + 40), line, size=32, bold=True, max_width=cards.W - 2 * cards.MARGIN
        )
        cards.draw_text(
            img,
            (cards.MARGIN, y + 96),
            "Furthest target reached counts; a stop before any target is -1R; cancelled signals have no result.",
            size=26,
            fill=theme.MUTED,
            max_width=cards.W - 2 * cards.MARGIN,
        )
        cards.draw_footer(img, "Solidus Signal Engine history, before the channel went live")
        return cards.to_png(img)
    except Exception as exc:  # pragma: no cover - defensive
        print(f"[SOLIDUS BACKFILL] summary card failed: {exc!r}", file=sys.stderr)
        return None


# ---------------------------------------------------------------- the plan


def default_renderer(sig: Signal, bars: Candles) -> Optional[bytes]:
    return asyncio.run(chart.render_signal_png(sig, bars=bars))


def build_plan(
    data: dict[str, Any], candles: Candles, *, registry: Any = None, renderer: Renderer = default_renderer
) -> list[PlanItem]:
    """Every post of the backfill in send order. Raises on malformed JSON (this is an offline tool)."""
    otext, oents = compose([("NEWS", "e"), (" ", None), (OPENING_NOTE, None), ("\n", None), *BRAND_PARTS])
    plan: list[PlanItem] = [PlanItem(post=Post(text=otext, entities=oents, name="opening"), kind="opening")]
    rows: list[TradeRow] = []
    for item in data["signals"]:
        sig = signal_of(item)
        at = float(item["signal_time"])
        fmt = formatter.format_signal(sig, registry=registry)
        png = renderer(sig, bars_at(candles, at))
        if png is None:
            print(f"[SOLIDUS BACKFILL] ref={sig.ref} chart missing, text only", file=sys.stderr)
        parent = len(plan)
        plan.append(
            PlanItem(
                post=Post(text=fmt.text, entities=fmt.entities, image_png=png, name=f"signal {sig.ref}"),
                kind="signal",
                ref=sig.ref,
                at=at,
            )
        )
        for event in item["events"]:
            if event["kind"] not in UPDATE_KINDS or not event.get("message", True):
                continue  # the silent stop after a target: the engine sends nothing
            upd = update_of(sig.ref, event)
            ufmt = formatter.format_update(upd, sig, registry=registry)
            plan.append(
                PlanItem(
                    post=Post(text=ufmt.text, entities=ufmt.entities, name=f"{upd.kind} {sig.ref}"),
                    kind="update",
                    ref=sig.ref,
                    at=float(event["time"]),
                    reply_to=parent,
                )
            )
        rows.append(trade_row(item))
    tot = totals(rows)
    stext, sents = summary_text(tot)
    plan.append(
        PlanItem(
            post=Post(text=stext, entities=sents, image_png=summary_card(rows, tot), name="summary"),
            kind="summary",
        )
    )
    return plan


# ---------------------------------------------------------------- outputs


def entity_json(entity: Any) -> dict[str, Any]:
    raw = entity.to_dict()
    extra = {k: v for k, v in raw.items() if k not in ("_", "offset", "length")}
    return {"type": type(entity).__name__, "offset": entity.offset, "length": entity.length, "extra": extra}


def plan_json(plan: Sequence[PlanItem]) -> list[dict[str, Any]]:
    return [
        {
            "index": i,
            "name": item.post.name,
            "kind": item.kind,
            "ref": item.ref,
            "at": item.at,
            "reply_to": item.reply_to,
            "text": item.post.text,
            "entities": [entity_json(e) for e in item.post.entities],
            "image_png_b64": (
                base64.b64encode(item.post.image_png).decode() if item.post.image_png else None
            ),
        }
        for i, item in enumerate(plan)
    ]


def write_preview(plan: Sequence[PlanItem], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Solidus backfill preview",
        "",
        "Engine history posts in send order. Nothing here was sent. `reply_to` is the post number replied to.",
        "",
        "| # | Kind | Ref | Reply to | Image | Caption length (UTF-16) | Entities |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, item in enumerate(plan):
        stem = f"{i:03d}"
        (out_dir / f"{stem}.txt").write_text(item.post.text, encoding="utf8")
        image = ""
        if item.post.image_png:
            (out_dir / f"{stem}.png").write_bytes(item.post.image_png)
            image = f"[{stem}.png]({stem}.png)"
        ents = ", ".join(f"{type(e).__name__[13:]}@{e.offset}+{e.length}" for e in item.post.entities)
        reply = f"{item.reply_to:03d}" if item.reply_to is not None else ""
        lines.append(
            f"| [{stem}]({stem}.txt) | {item.kind} | {item.ref or ''} | {reply} | {image} | "
            f"{utf16_len(item.post.text)} | {ents} |"
        )
    (out_dir / "index.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def record_ledger(data: dict[str, Any], ledger: Ledger) -> tuple[int, int]:
    """Record every signal (source "backfill") and every event; returns (new signals, new updates)."""
    new_signals = new_updates = 0
    for item in data["signals"]:
        sig = signal_of(item)
        if ledger.record_signal(
            sig, posted_at=float(item["signal_time"]), dest_msg_id=None, source="backfill"
        ):
            new_signals += 1
        for event in item["events"]:
            if event["kind"] not in UPDATE_KINDS + ("stop_silent",):
                continue
            if ledger.record_update(update_of(sig.ref, event), at=float(event["time"]), dest_msg_id=None):
                new_updates += 1
    return new_signals, new_updates


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON, help="backfill JSON from make_backfill.py")
    parser.add_argument(
        "--data-dir", type=Path, default=DEFAULT_DATA, help="folder with oanda_xauusd_<tf>m.csv"
    )
    parser.add_argument("--preview", type=Path, help="write NNN.png / NNN.txt and index.md here")
    parser.add_argument("--emit-json", type=Path, help="write the send plan here")
    parser.add_argument("--ledger", type=Path, help="record the signals and updates in this ledger file")
    parser.add_argument(
        "--allow-live-ledger",
        action="store_true",
        help=f"allow --ledger on a file named {LIVE_LEDGER_NAME} (the live ledger's name)",
    )
    args = parser.parse_args(argv)
    if not (args.preview or args.emit_json or args.ledger):
        parser.error("choose at least one of --preview, --emit-json, --ledger")
    if args.ledger and args.ledger.name.lower() == LIVE_LEDGER_NAME.lower() and not args.allow_live_ledger:
        parser.error(
            f"--ledger {args.ledger} has the live ledger's name ({LIVE_LEDGER_NAME}); backfill rows do not"
            " belong in the production ledger. Pass --allow-live-ledger if you really mean it."
        )
    data = load_backfill(args.json)
    if args.preview or args.emit_json:
        plan = build_plan(data, load_candles(args.data_dir))
        if args.preview:
            write_preview(plan, args.preview)
            print(f"preview: {len(plan)} posts in {args.preview}")
        if args.emit_json:
            args.emit_json.parent.mkdir(parents=True, exist_ok=True)
            args.emit_json.write_text(
                json.dumps(plan_json(plan), ensure_ascii=False, indent=1), encoding="utf8"
            )
            print(f"send plan: {len(plan)} posts in {args.emit_json}")
    if args.ledger:
        ledger = Ledger(args.ledger)
        try:
            new_signals, new_updates = record_ledger(data, ledger)
        finally:
            ledger.close()
        print(f"ledger: {new_signals} new signals, {new_updates} new updates in {args.ledger}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
