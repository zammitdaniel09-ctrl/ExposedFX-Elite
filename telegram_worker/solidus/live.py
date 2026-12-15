"""Instant updates: fills, targets and stops posted when price touches them, not when the 3m candle closes.

The engine judges a trade once per closed 3m candle, so its own alerts come up to three minutes after the
touch. This module streams the same OANDA:XAUUSD chart from TradingView (tv_candles' public socket, a 1m series
whose forming candle updates about once a second) and checks every live trade on each update. What it finds goes
through Relay.handle_update, so wording, replies, write-ahead and "once per (ref, kind)" are the relay's. The
engine's alert for the same event arrives later and is dropped as a duplicate; when the stream is down those
alerts still post everything at the candle close, as before.

Rules (Book, pure and tested):
- only prices from after the signal's candle count (the engine's rule); signals themselves stay candle-close;
- the first touch wins and is final: a stop inside the fill candle, or before a target in the same candle,
  ends the trade although the engine counts those differently (24 of 905 past signals). Such a trade is marked
  with Ledger.mark_live_final and the relay drops whatever the engine says about it afterwards;
- when one update covers both the stop and a target (only after a reconnect, when whole 1m candles are read
  back), the stop is taken; in the update that fills, a target counts only if price is beyond it at the end;
- an unfilled order is cancelled by the engine at a candle close and that alert takes a few seconds, so a fill
  seen in the first HOLD_SECONDS of a 3m candle waits until then and is dropped if the cancel came.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from telegram_worker import tv_candles
from telegram_worker.solidus.types import Signal, Update

SYMBOL = "OANDA:XAUUSD"
HISTORY = 300  # 1m candles read on connect: what happened while the worker was away
CANDLE = 180
HOLD_SECONDS = 8.0
RELOAD_SECONDS = 15.0
RETRY_SECONDS = 5.0  # a send that failed
SILENCE_SECONDS = 45.0  # TradingView sends a heartbeat about every 10 s, also when the market is closed
DOWN_ALERT_SECONDS = 600.0


@dataclass(frozen=True)
class Move:
    """Where price went since the previous update, inside the 1m candle that opened at `bar`."""

    bar: float
    low: float
    high: float
    last: float


class Moves:
    """Turns repeated snapshots of forming candles into what is new in each of them."""

    def __init__(self) -> None:
        self.seen: dict[float, tuple[float, float]] = {}

    def feed(self, rows: list[list[float]]) -> list[Move]:
        out = []
        for row in sorted(rows):
            bar, high, low, last = row[0], row[2], row[3], row[4]
            if self.seen and bar < max(self.seen) - 1 and bar not in self.seen:
                continue  # older than everything tracked
            old = self.seen.get(bar)
            if old is None:
                out.append(Move(bar, low, high, last))
            else:
                new_low = low if low < old[0] else last
                new_high = high if high > old[1] else last
                out.append(Move(bar, min(new_low, last), max(new_high, last), last))
            self.seen[bar] = (low, high)
        for bar in sorted(self.seen)[:-HISTORY]:
            del self.seen[bar]
        return out


@dataclass
class Trade:
    sig: Signal
    start: float  # only candles opening at or after this count
    filled: bool = False
    hits: int = 0
    queue: list[Update] = field(default_factory=list)  # found, not posted yet, in order
    final: bool = False

    @property
    def buy(self) -> bool:
        return self.sig.side == "BUY"

    def _reached(self, level: float, move: Move) -> bool:  # in the trade's direction
        return move.high >= level if self.buy else move.low <= level

    def _against(self, level: float, move: Move) -> bool:
        return move.low <= level if self.buy else move.high >= level

    def _add(self, kind: str, price: float, pips: Optional[float] = None) -> None:
        self.queue.append(Update(self.sig.ref, kind, price, pips))

    def check(self, move: Move) -> None:
        if self.final or move.bar < self.start:
            return
        sig = self.sig
        filling = not self.filled
        if filling:
            if not self._against(sig.entry, move):
                return
            self.filled = True
            self._add("fill", sig.entry)
        if self._against(sig.sl, move):
            self.final = True
            if self.hits:
                self._add("close", sig.sl)
            else:
                self._add("sl", sig.sl, -abs(sig.sl_pips))
            return
        end = Move(move.bar, move.last, move.last, move.last) if filling else move
        for n, level in enumerate((sig.tp1, sig.tp2, sig.tp3), 1):
            if n > self.hits and self._reached(level, end):
                self.hits = n
                self._add(f"tp{n}", level, abs(sig.tp_pips[n - 1]))
        self.final = self.hits == 3


def trade_of(row: Any) -> Trade:
    """A ledger TradeRow (not final) as a Trade. Prices count from the candle after the signal, or from the
    first full minute after the last thing recorded about it."""
    start = int(row.signal.ref[:13]) / 1000 + CANDLE
    if row.last_at is not None:
        start = max(start, math.ceil(row.last_at / 60) * 60)
    return Trade(row.signal, start, filled=row.filled_at is not None, hits=row.tp_hit)


class Book:
    """The trades being watched, and the recent moves a trade that appears late is replayed over."""

    def __init__(self) -> None:
        self.trades: dict[str, Trade] = {}
        self.recent: list[Move] = []

    def sync(self, rows: list[Any]) -> None:
        """Follow the ledger: add new trades, drop finished ones, take over what the engine's alerts posted."""
        live = {row.signal.ref: row for row in rows}
        for ref in [r for r, t in self.trades.items() if r not in live and not t.queue]:
            del self.trades[ref]
        for ref, row in live.items():
            trade = self.trades.get(ref)
            if trade is None:
                trade = self.trades[ref] = trade_of(row)
                for move in self.recent:
                    trade.check(move)
            else:
                trade.filled = trade.filled or row.filled_at is not None
                trade.hits = max(trade.hits, row.tp_hit)

    def move(self, move: Move) -> None:
        self.recent.append(move)
        del self.recent[:-3000]
        for trade in self.trades.values():
            trade.check(move)


class Stream:
    """One TradingView chart session; rows() yields the 1m candles of every message."""

    def __init__(self, connect: Optional[tv_candles.Connect] = None) -> None:
        self.connect = connect or tv_candles._default_connect
        self.socket: Any = None

    async def open(self) -> None:
        self.socket = await self.connect()
        self.session = tv_candles.session_id(random.Random())
        for message in tv_candles.opening_frames(SYMBOL, {self.session: "1"}, HISTORY):
            await self.socket.send(message)

    async def rows(self) -> list[list[float]]:
        raw = await asyncio.wait_for(self.socket.recv(), SILENCE_SECONDS)
        out: list[list[float]] = []
        for part in tv_candles.split_frames(raw.decode("utf-8") if isinstance(raw, bytes) else raw):
            if part.startswith("~h~"):
                await self.socket.send(f"~m~{len(part)}~m~{part}")
            elif part.startswith("{"):
                data = json.loads(part)
                method, params = data.get("m"), data.get("p") or []
                if method in tv_candles.ERRORS:
                    raise tv_candles.CandleError(f"tradingview {method}: {str(params)[:200]}")
                if method in ("timescale_update", "du") and len(params) > 1 and isinstance(params[1], dict):
                    series = params[1].get("sds_1")
                    if isinstance(series, dict):
                        out += [[float(v) for v in item["v"][:5]] for item in series.get("s") or []]
        return out

    async def close(self) -> None:
        if self.socket is not None:
            await self.socket.close()


class Tracker:
    def __init__(
        self,
        relay: Any,
        log: logging.Logger,
        *,
        stream: Callable[[], Any] = Stream,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.relay = relay
        self.log = log
        self.stream = stream
        self.clock = clock
        self.book = Book()
        self.moves = Moves()
        self.version = -1
        self.loaded_at = 0.0
        self.retry_at: dict[str, float] = {}
        self.last_word_at = 0.0

    async def reload(self) -> None:
        now = self.clock()
        if self.version == self.relay.version and now - self.loaded_at < RELOAD_SECONDS:
            return
        version = self.relay.version
        rows = await self.relay.db(self.relay.ledger.active)
        self.book.sync(rows)
        self.version, self.loaded_at = version, now

    def _held(self, upd: Update) -> bool:
        return upd.kind == "fill" and self.clock() % CANDLE < HOLD_SECONDS

    async def flush(self) -> None:
        """Post what was found, oldest first per trade. A failed send is retried; nothing is skipped over."""
        for ref, trade in list(self.book.trades.items()):
            while trade.queue and self.clock() >= self.retry_at.get(ref, 0.0):
                upd = trade.queue[0]
                if self._held(upd):
                    break
                outcome = await self.relay.handle_update(
                    upd, "live", final=upd.kind in ("sl", "close", "tp3")
                )
                if outcome == "failed":
                    self.retry_at[ref] = self.clock() + RETRY_SECONDS
                    break
                if outcome == "gone":  # cancelled or finished meanwhile: nothing more to say about it
                    trade.queue.clear()
                    trade.final = True
                    break
                trade.queue.pop(0)

    async def step(self, rows: list[list[float]]) -> None:
        await self.reload()
        for move in self.moves.feed(rows):
            self.book.move(move)
        await self.flush()

    async def _connected(self) -> None:
        stream = self.stream()
        try:
            await stream.open()
            first = True
            pending = asyncio.ensure_future(stream.rows())
            try:
                while True:
                    # Wake up at least once a second too: a held fill or a retry must not wait for a price.
                    done, _ = await asyncio.wait({pending}, timeout=1.0)
                    rows = pending.result() if done else []
                    if done:
                        pending = asyncio.ensure_future(stream.rows())
                    if rows and first:
                        first = False
                        self.log.warning("[SOLIDUS LIVE READY] symbol=%s candles=%s", SYMBOL, len(rows))
                        self.last_word_at = self.clock()  # a heartbeat counts: no prices on a weekend is fine
                    await self.step(rows)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        finally:
            await stream.close()

    async def run(self, sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        """For the life of the relay; a broken stream is reopened and the gap read back."""
        self.last_word_at = self.clock()
        wait = 1.0
        while True:
            started = self.clock()
            try:
                await self._connected()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.warning("[SOLIDUS LIVE RECONNECT] %s: %s", type(exc).__name__, str(exc)[:200])
            if self.clock() - self.last_word_at > DOWN_ALERT_SECONDS:
                self.relay.alert(
                    "live_feed_down",
                    "The Solidus live price feed has been down for over 10 minutes. Updates still post, but at the"
                    " close of each 3 minute candle.",
                )
            wait = 1.0 if self.clock() - started > 60 else min(wait * 2, 30.0)
            await sleep(wait)
