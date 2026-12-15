"""Instant updates (telegram_worker/solidus/live.py): price rules, the real relay and ledger, a fake feed."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_solidus_webhook import FakeClient  # noqa: E402

from telegram_worker.solidus import ledger, live, relay  # noqa: E402
from telegram_worker.solidus.types import Signal, Update  # noqa: E402

LOG = logging.getLogger("test.solidus.live")
T = 1797323040  # a 3m candle; prices count from T + 180
GO = T + 180
SELL = Signal(
    f"{T}000S",
    "SELL",
    "XAUUSD",
    "3",
    100.0,
    102.0,
    98.5,
    97.0,
    94.0,
    20.0,
    (15.0, 30.0, 60.0),
    (0.75, 1.5, 3.0),
)
BUY = Signal(
    f"{T}000B",
    "BUY",
    "XAUUSD",
    "3",
    100.0,
    98.0,
    101.5,
    103.0,
    106.0,
    20.0,
    (15.0, 30.0, 60.0),
    (0.75, 1.5, 3.0),
)


def kinds(sig: Signal, *moves: tuple[float, float, float, float]) -> list[str]:
    trade = live.Trade(sig, GO)
    for move in moves:
        trade.check(live.Move(*move))
    return [u.kind for u in trade.queue]


class RuleTests(unittest.TestCase):
    def test_both_sides_in_order(self) -> None:
        self.assertEqual(kinds(SELL, (GO, 99, 100, 99.5), (GO, 98.5, 99, 98.6)), ["fill", "tp1"])
        self.assertEqual(kinds(BUY, (GO, 100, 101, 100), (GO, 100, 106, 106)), ["fill", "tp1", "tp2", "tp3"])
        self.assertEqual(
            kinds(SELL, (GO, 99, 100, 100), (GO, 100, 102, 102), (GO, 90, 90, 90)), ["fill", "sl"]
        )
        self.assertEqual(
            kinds(BUY, (GO, 100, 100, 100), (GO, 102, 102, 102), (GO, 98, 98, 98)), ["fill", "tp1", "close"]
        )

    def test_prices_before_the_signal_candle_closed_do_not_count(self) -> None:
        self.assertEqual(kinds(SELL, (GO - 60, 90, 110, 100)), [])

    def test_a_gap_candle_takes_the_stop_and_never_an_earlier_target(self) -> None:
        self.assertEqual(kinds(SELL, (GO, 94, 102, 99)), ["fill", "sl"])
        self.assertEqual(kinds(SELL, (GO, 94, 100, 99)), ["fill"])  # the low may be from before the fill
        self.assertEqual(kinds(SELL, (GO, 98, 100, 98.2)), ["fill", "tp1"])

    def test_moves_report_only_what_is_new(self) -> None:
        moves = live.Moves()
        moves.feed([[60, 10, 12, 8, 11]])
        self.assertEqual(moves.feed([[60, 10, 12, 8, 9]]), [live.Move(60, 9, 9, 9)])
        self.assertEqual(moves.feed([[60, 10, 13, 8, 9]]), [live.Move(60, 9, 13, 9)])
        self.assertEqual(moves.feed([[120, 9, 9, 7, 8]]), [live.Move(120, 7, 9, 8)])


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        env = patch.dict("os.environ", {"SOLIDUS_LIVE": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.book = ledger.Ledger(Path(tmp.name) / "l.sqlite3")
        self.addCleanup(self.book.close)
        self.now = float(GO + 20)
        clock = patch.object(ledger.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client = FakeClient()
        self.relay = relay.Relay(self.client, self.book, LOG, clock=lambda: self.now)
        self.relay.ready = True
        self.relay.alert = lambda *a, **k: None  # type: ignore[method-assign]
        self.tracker = live.Tracker(self.relay, LOG, clock=lambda: self.now)
        self.mid = 0

    def add(self, sig: Signal, dest: int = 50) -> None:
        self.book.record_signal(sig, posted_at=float(GO), dest_msg_id=dest)
        self.relay.version += 1

    async def price(self, *prices: float) -> None:
        for p in prices:
            bar = self.now // 60 * 60
            old = self.tracker.moves.seen.get(bar, (p, p))
            await self.tracker.step([[bar, p, max(p, old[1]), min(p, old[0]), p]])
            self.now += 1

    async def engine(self, kind: str, sig: Signal = SELL, price: float = 1.0) -> None:
        self.mid += 1
        message = SimpleNamespace(id=self.mid, date=None, message="x")
        async with self.relay.lock:
            await self.relay._update(message, self.mid, Update(sig.ref, kind, price, 5.0), "webhook")

    def heads(self) -> list[str]:
        return [text.split("\n")[0].split(" ", 1)[1].split(" — ")[0] for text, _ in self.client.sent]

    async def test_posts_at_the_touch_and_the_engine_repeats_nothing(self) -> None:
        self.add(SELL)
        await self.price(99, 100, 99, 98.5)
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED", "TP1 HIT"])
        self.assertEqual({reply for _, reply in self.client.sent}, {50})
        for kind in ("fill", "tp1"):
            await self.engine(kind)
        await self.price(97, 94, 110)
        for kind in ("tp2", "tp3", "sl", "close"):
            await self.engine(kind)
        self.assertEqual(self.heads()[2:], ["TP2 HIT", "TP3 HIT"])

    async def test_the_stop_is_final_whatever_the_engine_says(self) -> None:
        self.add(SELL)
        await self.price(100, 102)
        for kind in ("fill", "tp1", "tp2", "tp3", "close"):
            await self.engine(kind)
        await self.price(94)
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED", "SL HIT"])
        row = self.book.trade(SELL.ref)
        assert row is not None
        self.assertEqual((row.state, row.result_r), ("stopped", -1.0))

    async def test_engine_stop_after_a_live_target_closes_instead(self) -> None:
        self.add(SELL)
        await self.price(100, 98.4)
        await self.engine("sl")
        self.assertEqual(self.heads()[-1], "TRADE CLOSED")

    async def test_a_cancel_at_the_candle_close_beats_a_fill_seen_just_after_it(self) -> None:
        self.add(SELL)
        self.now = float(GO + 180 + 1)
        await self.price(100)
        self.assertEqual(self.heads(), [])
        await self.engine("cancel")
        await self.price(*[100] * 12)
        self.assertEqual(self.heads(), ["TRADE CANCELLED"])

    async def test_a_held_fill_goes_out_by_itself_and_then_a_cancel_is_dropped(self) -> None:
        self.add(SELL)
        self.now = float(GO + 180 + 1)
        await self.price(100, 99)
        self.now = float(GO + 180 + 9)
        await self.tracker.step([])
        await self.engine("cancel")
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED"])

    async def test_a_failed_send_is_retried_in_order(self) -> None:
        self.add(SELL)
        self.client.fail = 2  # the send and its plain-text second try
        await self.price(100, 98.5)
        self.assertEqual(self.heads(), [])
        self.now += 6
        await self.tracker.step([])
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED", "TP1 HIT"])

    async def test_a_restart_repeats_nothing_and_reads_the_gap_back(self) -> None:
        self.add(SELL)
        await self.price(100, 98.5)
        self.now += 300
        again = live.Tracker(self.relay, LOG, clock=lambda: self.now)
        await again.step([[GO, 100, 100, 98.5, 99], [GO + 120, 99, 99, 96.9, 98], [GO + 240, 98, 99, 98, 99]])
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED", "TP1 HIT", "TP2 HIT"])

    async def test_a_signal_that_posts_late_is_replayed_over_what_was_missed(self) -> None:
        await self.price(99, 100, 99)
        self.add(SELL)
        await self.price(99)
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED"])

    async def test_the_feed_reconnects_and_answers_heartbeats(self) -> None:
        self.add(SELL)
        sent: list[str] = []
        sockets = 0

        def packet(session: str, price: float) -> str:
            bar = [[GO, price, price, price, price]]
            data = {"m": "du", "p": [session, {"sds_1": {"s": [{"i": 1, "v": v} for v in bar]}}]}
            body = json.dumps(data)
            return f"~m~{len(body)}~m~{body}"

        class Socket:
            def __init__(self, prices: list[float]) -> None:
                self.prices = prices
                self.beat = True

            async def send(self, message: str) -> None:
                sent.append(message)

            async def recv(self) -> str:
                if self.beat:
                    self.beat = False
                    return "~m~4~m~~h~7"
                if not self.prices:
                    raise OSError("dropped")
                return packet("cs", self.prices.pop(0))

            async def close(self) -> None:
                pass

        async def connect() -> Any:
            nonlocal sockets
            sockets += 1
            return Socket([99.0, 100.0] if sockets == 1 else [98.5])

        async def sleep(_: float) -> None:
            if sockets >= 2:
                raise asyncio.CancelledError

        tracker = live.Tracker(self.relay, LOG, stream=lambda: live.Stream(connect), clock=lambda: self.now)
        with self.assertRaises(asyncio.CancelledError):
            await tracker.run(sleep)
        self.assertEqual(self.heads(), ["ZONE TRIGGERED/ACTIVATED", "TP1 HIT"])
        self.assertEqual(sent.count("~m~4~m~~h~7"), 2)


if __name__ == "__main__":
    unittest.main()
