"""Solidus ledger: every signal, its lifecycle updates and the intake messages already handled.

SQLite in DATA_DIR/solidus_ledger.sqlite3 (WAL journal, one shared connection behind a lock, so the
relay and the scheduler can use one Ledger from different tasks or threads). Tables are created on
first use and every write is idempotent, so a restart or a second Ledger on the same file is safe.

Result convention (docs/SOLIDUS_SPEC.md): the result of a trade is the furthest target reached, in
pips and R (each target's R comes from the signal itself, 0.75R / 1.5R / the signal's own TP3 R for
the current engine), or the stop (-1R, minus the stop pips) when no target was reached first. A
trade stopped after TP1 counts as TP1 reached. Cancelled and unfilled signals have no result.

Sends are write-ahead (H1): the relay records a signal or update with status "sending" before it is sent,
then "sent" with the channel message id after, or "failed" when the send provably did not happen (the send
raised). Only "failed" is retried, so a crash or a ledger error after Telegram accepted a post never posts it
twice (at most once). "not_posted" marks what was recorded but deliberately not posted (stale, parent never
posted, zero stop, gave up). Rows written before the status column existed read as "sent" when they have a
channel id and "not_posted" otherwise.

The busy timeout is short (BUSY_TIMEOUT_SECONDS): async callers run these methods in a thread
(asyncio.to_thread), and a locked file fails fast instead of stalling the worker; the relay retries later.

day(), week() and open_trades() leave out source="backfill" rows unless include_backfill=True, so
theoretical history never enters the live numbers.

Methods do not swallow sqlite errors: callers (relay, scheduler) catch and log them, as every
public Solidus entry does.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Optional, Union

from telegram_worker.solidus.types import Signal, Update

FILE_NAME = "solidus_ledger.sqlite3"
DEFAULT_TP_RR = (0.75, 1.5, 3.0)
UPDATE_KINDS = ("fill", "tp1", "tp2", "tp3", "sl", "cancel", "close")
BUSY_TIMEOUT_SECONDS = 1.0
BACKFILL_SOURCE = "backfill"

# Send status of a signal or update row (write-ahead, see the module docstring).
SENDING = "sending"  # written before the send; still there = the outcome is unknown, never resent
SENT = "sent"
FAILED = "failed"  # the send raised: nothing went out, the catch-up may retry it
NOT_POSTED = "not_posted"  # recorded on purpose without a post
STATUSES = (SENDING, SENT, FAILED, NOT_POSTED)

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS signals (ref TEXT PRIMARY KEY, data TEXT NOT NULL, posted_at REAL NOT NULL,"
    " dest_msg_id INTEGER, source TEXT NOT NULL DEFAULT 'live', status TEXT)",
    "CREATE INDEX IF NOT EXISTS signals_posted ON signals (posted_at)",
    "CREATE TABLE IF NOT EXISTS updates (ref TEXT NOT NULL, kind TEXT NOT NULL, price REAL, pips REAL,"
    " at REAL NOT NULL, dest_msg_id INTEGER, status TEXT, PRIMARY KEY (ref, kind))",
    "CREATE TABLE IF NOT EXISTS sources (msg_id INTEGER PRIMARY KEY, at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS live_final (ref TEXT PRIMARY KEY, at REAL NOT NULL)",
)


def default_path() -> Path:
    """DATA_DIR/solidus_ledger.sqlite3 (DATA_DIR as the MAIN worker uses it, default /data)."""
    return Path(os.environ.get("DATA_DIR", "/data")) / FILE_NAME


@dataclass(frozen=True)
class TradeRow:
    """One signal with everything known about it so far."""

    signal: Signal
    posted_at: float
    filled_at: Optional[float]
    cancelled_at: Optional[float]
    tp_hit: int  # 0..3, furthest target reached
    stopped: bool
    result_pips: Optional[float]
    result_r: Optional[float]
    state: str  # "pending" | "open" | "tp1" | "tp2" | "tp3" | "stopped" | "cancelled"
    stopped_at: Optional[float] = None
    closed_at: Optional[float] = None  # time of the final outcome (TP3, stop or cancel)
    last_at: Optional[float] = None  # time of the latest update on record


def _signal_to_json(sig: Signal) -> str:
    return json.dumps(asdict(sig), separators=(",", ":"))


def _signal_from_json(raw: str) -> Signal:
    data = json.loads(raw)
    data["tp_pips"] = tuple(float(x) for x in data.get("tp_pips") or (0.0, 0.0, 0.0))
    data["tp_rr"] = tuple(float(x) for x in data.get("tp_rr") or (0.0, 0.0, 0.0))
    return Signal(**data)


def _target_rr(sig: Signal, n: int) -> float:
    """R of target n (1..3): the signal's own figure, the engine default if it is missing."""
    try:
        value = float(sig.tp_rr[n - 1])
    except (IndexError, TypeError, ValueError):
        value = 0.0
    return value if value > 0 else DEFAULT_TP_RR[n - 1]


def _target_pips(sig: Signal, n: int, fallback: Optional[float]) -> float:
    try:
        value = abs(float(sig.tp_pips[n - 1]))
    except (IndexError, TypeError, ValueError):
        value = 0.0
    if value <= 0 and fallback is not None:
        value = abs(float(fallback))
    return value


def build_row(
    sig: Signal, posted_at: float, updates: dict[str, tuple[Optional[float], Optional[float], float]]
) -> TradeRow:
    """Fold a signal and its updates {kind: (price, pips, at)} into a TradeRow (the result convention)."""
    fill = updates.get("fill")
    cancel = updates.get("cancel")
    stop = updates.get("sl")
    close = updates.get("close")  # the engine's optional "stopped after a target" message
    tp_hit = max((n for n in (1, 2, 3) if f"tp{n}" in updates), default=0)
    end = stop or close
    stopped = end is not None
    # A target or the stop implies a fill even if the fill alert never arrived.
    implied = [u[2] for k, u in updates.items() if k in ("tp1", "tp2", "tp3", "sl", "close")]
    filled_at = fill[2] if fill else (min(implied) if implied else None)
    cancelled_at = cancel[2] if cancel else None
    result_pips: Optional[float] = None
    result_r: Optional[float] = None
    closed_at: Optional[float] = None
    if tp_hit:
        tp = updates[f"tp{tp_hit}"]
        result_pips = round(_target_pips(sig, tp_hit, tp[1]), 1)
        result_r = round(_target_rr(sig, tp_hit), 2)
        state = f"tp{tp_hit}"
        if tp_hit == 3:
            closed_at = tp[2]
        elif end is not None:
            closed_at = end[2]
    elif stop is not None:
        sl_pips = abs(float(sig.sl_pips)) if sig.sl_pips else abs(float(stop[1] or 0.0))
        result_pips = round(-sl_pips, 1)
        result_r = -1.0
        state = "stopped"
        closed_at = stop[2]
    elif close is not None:
        # A close with no target on record (the TP alert was missed): final, but no result is invented.
        state = "closed"
        closed_at = close[2]
    elif cancelled_at is not None:
        state = "cancelled"
        closed_at = cancelled_at
    elif filled_at is not None:
        state = "open"
    else:
        state = "pending"
    return TradeRow(
        signal=sig,
        posted_at=posted_at,
        filled_at=filled_at,
        cancelled_at=cancelled_at,
        tp_hit=tp_hit,
        stopped=stopped,
        result_pips=result_pips,
        result_r=result_r,
        state=state,
        stopped_at=end[2] if end else None,
        closed_at=closed_at,
        last_at=max((u[2] for u in updates.values()), default=None),
    )


def is_final(row: TradeRow) -> bool:
    """True once nothing more can happen to the trade (TP3, stopped or closed, or cancelled before a target)."""
    return row.tp_hit >= 3 or row.stopped or row.state in ("cancelled", "closed")


_LIVE_ONLY = " AND source != 'backfill'"


def _status(hit: Optional[tuple[Optional[str], Optional[int]]]) -> Optional[str]:
    """A row's (status, dest_msg_id) -> its status; rows from before the status column are read as final."""
    if hit is None:
        return None
    status, dest = hit
    if status:
        return str(status)
    return SENT if dest is not None else NOT_POSTED


def _day_bounds(day: dt.date, days: int = 1) -> tuple[float, float]:
    start = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    return start.timestamp(), (start + dt.timedelta(days=days)).timestamp()


class Ledger:
    """The Solidus trade ledger. All methods are synchronous and quick."""

    def __init__(self, path: Union[str, Path, None] = None, *, timeout: float = BUSY_TIMEOUT_SECONDS) -> None:
        self.path = Path(path) if path is not None else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False, timeout=float(timeout)
        )
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            for statement in _SCHEMA:
                self.db.execute(statement)
            for table in ("signals", "updates"):  # files made before the status column
                columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
                if "status" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN status TEXT")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    # signals
    def record_signal(
        self,
        sig: Signal,
        *,
        posted_at: float,
        dest_msg_id: Optional[int],
        source: str = "live",
        status: Optional[str] = None,
    ) -> bool:
        """Store a new signal. False if its ref is already in the ledger (nothing changes then).
        status defaults to "sent" with a channel id and "not_posted" without one."""
        if status is None:
            status = SENT if dest_msg_id is not None else NOT_POSTED
        with self._lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO signals (ref, data, posted_at, dest_msg_id, source, status)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (sig.ref, _signal_to_json(sig), float(posted_at), dest_msg_id, source, status),
            )
            return cur.rowcount == 1

    def set_dest_msg(self, ref: str, dest_msg_id: int) -> None:
        """The channel message id of a posted signal (its status becomes "sent")."""
        with self._lock:
            self.db.execute(
                "UPDATE signals SET dest_msg_id = ?, status = ? WHERE ref = ?", (dest_msg_id, SENT, ref)
            )

    def signal_status(self, ref: str) -> Optional[str]:
        """ "sending" | "sent" | "failed" | "not_posted", or None for an unknown ref."""
        with self._lock:
            hit = self.db.execute("SELECT status, dest_msg_id FROM signals WHERE ref = ?", (ref,)).fetchone()
        return _status(hit)

    def set_signal_status(self, ref: str, status: str) -> None:
        with self._lock:
            self.db.execute("UPDATE signals SET status = ? WHERE ref = ?", (status, ref))

    def get_signal(self, ref: str) -> Optional[Signal]:
        with self._lock:
            hit = self.db.execute("SELECT data FROM signals WHERE ref = ?", (ref,)).fetchone()
        return _signal_from_json(hit[0]) if hit else None

    def dest_msg_id(self, ref: str) -> Optional[int]:
        with self._lock:
            hit = self.db.execute("SELECT dest_msg_id FROM signals WHERE ref = ?", (ref,)).fetchone()
        return int(hit[0]) if hit and hit[0] is not None else None

    # updates
    def record_update(
        self, upd: Update, *, at: float, dest_msg_id: Optional[int], status: Optional[str] = None
    ) -> bool:
        """Store one lifecycle update. False if this (ref, kind) is already recorded.
        status defaults to "sent" with a channel id and "not_posted" without one."""
        if status is None:
            status = SENT if dest_msg_id is not None else NOT_POSTED
        with self._lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO updates (ref, kind, price, pips, at, dest_msg_id, status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (upd.ref, upd.kind, upd.price, upd.pips, float(at), dest_msg_id, status),
            )
            return cur.rowcount == 1

    def update_status(self, ref: str, kind: str) -> Optional[str]:
        """Send status of one update, or None when this (ref, kind) is not recorded."""
        with self._lock:
            hit = self.db.execute(
                "SELECT status, dest_msg_id FROM updates WHERE ref = ? AND kind = ?", (ref, kind)
            ).fetchone()
        return _status(hit)

    def set_update_status(self, ref: str, kind: str, status: str) -> None:
        with self._lock:
            self.db.execute("UPDATE updates SET status = ? WHERE ref = ? AND kind = ?", (status, ref, kind))

    def set_update_dest(self, ref: str, kind: str, dest_msg_id: int) -> None:
        """The channel message id of a posted update (its status becomes "sent")."""
        with self._lock:
            self.db.execute(
                "UPDATE updates SET dest_msg_id = ?, status = ? WHERE ref = ? AND kind = ?",
                (dest_msg_id, SENT, ref, kind),
            )

    # intake messages
    def seen_source(self, msg_id: int) -> bool:
        with self._lock:
            return (
                self.db.execute("SELECT 1 FROM sources WHERE msg_id = ?", (int(msg_id),)).fetchone()
                is not None
            )

    def mark_source(self, msg_id: int) -> None:
        with self._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO sources (msg_id, at) VALUES (?, ?)", (int(msg_id), time.time())
            )

    # views
    def _rows(self, where: str, args: Iterable[object]) -> list[TradeRow]:
        with self._lock:
            signals = self.db.execute(
                f"SELECT ref, data, posted_at FROM signals WHERE {where} ORDER BY posted_at, ref", tuple(args)
            ).fetchall()
            refs = [s[0] for s in signals]
            updates: dict[str, dict[str, tuple[Optional[float], Optional[float], float]]] = {
                r: {} for r in refs
            }
            for start in range(0, len(refs), 500):
                chunk = refs[start : start + 500]
                marks = ",".join("?" * len(chunk))
                for ref, kind, price, pips, at in self.db.execute(
                    f"SELECT ref, kind, price, pips, at FROM updates WHERE ref IN ({marks})", chunk
                ):
                    updates[ref][kind] = (price, pips, at)
        return [
            build_row(_signal_from_json(data), posted_at, updates[ref]) for ref, data, posted_at in signals
        ]

    def trade(self, ref: str, *, include_backfill: bool = True) -> Optional[TradeRow]:
        """One signal with its updates so far, or None."""
        where = "ref = ?" + ("" if include_backfill else _LIVE_ONLY)
        rows = self._rows(where, (ref,))
        return rows[0] if rows else None

    def day(self, date_utc: dt.date, *, include_backfill: bool = False) -> list[TradeRow]:
        """Every signal posted that UTC day, oldest first, with its updates so far (backfill rows only
        with include_backfill=True)."""
        start, end = _day_bounds(date_utc)
        where = "posted_at >= ? AND posted_at < ?" + ("" if include_backfill else _LIVE_ONLY)
        return self._rows(where, (start, end))

    def week(self, monday_utc: dt.date, *, include_backfill: bool = False) -> list[TradeRow]:
        """Every signal posted in the 7 UTC days from monday_utc, oldest first (backfill rows only with
        include_backfill=True)."""
        start, end = _day_bounds(monday_utc, 7)
        where = "posted_at >= ? AND posted_at < ?" + ("" if include_backfill else _LIVE_ONLY)
        return self._rows(where, (start, end))

    def mark_live_final(self, ref: str) -> None:
        """The live price tracker ended this trade: the engine's later alerts about it are not posted."""
        with self._lock:
            self.db.execute("INSERT OR IGNORE INTO live_final (ref, at) VALUES (?, ?)", (ref, time.time()))

    def is_live_final(self, ref: str) -> bool:
        with self._lock:
            return self.db.execute("SELECT 1 FROM live_final WHERE ref = ?", (ref,)).fetchone() is not None

    def active(self, days: int = 7) -> list[TradeRow]:
        """Posted signals with no final outcome yet (pending or running), oldest first."""
        rows = self._rows("posted_at >= ? AND status = ?" + _LIVE_ONLY, (time.time() - days * 86400, SENT))
        return [row for row in rows if not is_final(row)]

    def open_trades(self, *, include_backfill: bool = False) -> list[TradeRow]:
        """Filled trades with no final outcome yet (running, including after TP1 or TP2)."""
        live = "" if include_backfill else " AND ref IN (SELECT ref FROM signals WHERE source != 'backfill')"
        with self._lock:
            refs = [
                r[0]
                for r in self.db.execute(
                    "SELECT DISTINCT ref FROM updates WHERE kind IN ('fill', 'tp1', 'tp2') AND ref NOT IN"
                    " (SELECT ref FROM updates WHERE kind IN ('tp3', 'sl', 'close'))" + live
                )
            ]
        if not refs:
            return []
        rows: list[TradeRow] = []
        for start in range(0, len(refs), 500):
            chunk = refs[start : start + 500]
            rows.extend(self._rows(f"ref IN ({','.join('?' * len(chunk))})", chunk))
        rows.sort(key=lambda r: (r.posted_at, r.signal.ref))
        return [r for r in rows if r.filled_at is not None and not is_final(r)]
