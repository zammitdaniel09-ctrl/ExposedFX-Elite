"""Solidus relay, sender and start hook: intake alerts -> channel posts, dedupe, stale rule, catch-up,
the off switch and a start that can never raise into the worker. Fake Telethon client, fake
formatter, chart and ledger; no network."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
if not getattr(package, "__path__", None):
    package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import state_store  # noqa: E402
from telegram_worker.solidus import config, main as solidus_main, relay, sender  # noqa: E402
from telegram_worker.solidus.types import Formatted, Signal, Update  # noqa: E402
from telethon import events  # noqa: E402

NOW = 1_800_000_000.0
LOG = logging.getLogger("solidus-test")


def make_signal(ref: str = "1797283260000S") -> Signal:
    return Signal(
        ref=ref,
        side="SELL",
        symbol="XAUUSD",
        timeframe="3",
        entry=3664.55,
        sl=3668.43,
        tp1=3661.64,
        tp2=3658.73,
        tp3=3652.91,
        sl_pips=38.8,
        tp_pips=(29.1, 58.2, 116.4),
        tp_rr=(0.75, 1.5, 3.0),
    )


def msg(mid: int, text: str, age: float = 5.0) -> SimpleNamespace:
    return SimpleNamespace(id=mid, message=text, date=datetime.fromtimestamp(NOW - age, timezone.utc))


class FakeFormatter:
    """'SIG <ref>' is a signal, 'UPD <ref> <kind>' an update, anything else is not an alert."""

    def __init__(self) -> None:
        self.update_parents: list[Optional[Signal]] = []
        self.registries: list[Any] = []
        self.update_kwargs: list[dict[str, Any]] = []

    def parse_alert(self, text: str) -> Any:
        parts = text.split()
        if len(parts) == 2 and parts[0] == "SIG":
            return make_signal(parts[1])
        if len(parts) == 2 and parts[0] == "ZERO":  # stop on the entry, 0 pips
            sig = make_signal(parts[1])
            return Signal(**{**sig.__dict__, "sl": sig.entry, "sl_pips": 0.0})
        if len(parts) == 3 and parts[0] == "UPD":
            return Update(ref=parts[1], kind=parts[2], price=3661.64, pips=29.1)
        return None

    def format_signal(self, sig: Signal, *, registry: Any = None) -> Formatted:
        self.registries.append(registry)
        return Formatted(kind="signal", text=f"Signal {sig.ref}", entities=["E1"], signal=sig)

    def format_update(
        self, upd: Update, parent: Optional[Signal], *, registry: Any = None, **kwargs: Any
    ) -> Formatted:
        self.registries.append(registry)
        self.update_parents.append(parent)
        self.update_kwargs.append(kwargs)
        return Formatted(kind="update", text=f"{upd.kind} {upd.ref}", entities=["E2"], update=upd)


class FakeChart:
    def __init__(self, png: Optional[bytes] = b"\x89PNG fake", delay: float = 0.0) -> None:
        self.png = png
        self.delay = delay
        self.calls = 0

    async def render_signal_png(self, sig: Signal, *, bars: Any = None) -> Optional[bytes]:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.png


class FakeLedger:
    """The Ledger API the relay uses, in memory, with the write-ahead send status."""

    def __init__(self) -> None:
        self.signals: dict[str, tuple[Signal, float, Optional[int], str]] = {}
        self.updates: dict[tuple[str, str], tuple[Update, float, Optional[int]]] = {}
        self.sources: set[int] = set()
        self.status: dict[Any, str] = {}  # ref or (ref, kind) -> send status
        self.fail_next: dict[str, int] = {}  # method name -> how many calls raise

    def _maybe_fail(self, name: str) -> None:
        if self.fail_next.get(name):
            self.fail_next[name] -= 1
            raise sqlite3.OperationalError("database is locked")

    def record_signal(
        self,
        sig: Signal,
        *,
        posted_at: float,
        dest_msg_id: Optional[int],
        source: str = "live",
        status: Optional[str] = None,
    ) -> bool:
        self._maybe_fail("record_signal")
        if sig.ref in self.signals:
            return False
        self.signals[sig.ref] = (sig, posted_at, dest_msg_id, source)
        self.status[sig.ref] = status or ("sent" if dest_msg_id is not None else "not_posted")
        return True

    def set_dest_msg(self, ref: str, dest_msg_id: int) -> None:
        self._maybe_fail("set_dest_msg")
        sig, posted_at, _, source = self.signals[ref]
        self.signals[ref] = (sig, posted_at, dest_msg_id, source)
        self.status[ref] = "sent"

    def signal_status(self, ref: str) -> Optional[str]:
        return self.status.get(ref) if ref in self.signals else None

    def set_signal_status(self, ref: str, status: str) -> None:
        self._maybe_fail("set_signal_status")
        self.status[ref] = status

    def update_status(self, ref: str, kind: str) -> Optional[str]:
        return self.status.get((ref, kind)) if (ref, kind) in self.updates else None

    def set_update_status(self, ref: str, kind: str, status: str) -> None:
        self._maybe_fail("set_update_status")
        self.status[(ref, kind)] = status

    def set_update_dest(self, ref: str, kind: str, dest_msg_id: int) -> None:
        self._maybe_fail("set_update_dest")
        upd, at, _ = self.updates[(ref, kind)]
        self.updates[(ref, kind)] = (upd, at, dest_msg_id)
        self.status[(ref, kind)] = "sent"

    def get_signal(self, ref: str) -> Optional[Signal]:
        row = self.signals.get(ref)
        return row[0] if row else None

    def dest_msg_id(self, ref: str) -> Optional[int]:
        row = self.signals.get(ref)
        return row[2] if row else None

    def record_update(
        self, upd: Update, *, at: float, dest_msg_id: Optional[int], status: Optional[str] = None
    ) -> bool:
        self._maybe_fail("record_update")
        key = (upd.ref, upd.kind)
        if key in self.updates:
            return False
        self.updates[key] = (upd, at, dest_msg_id)
        self.status[key] = status or ("sent" if dest_msg_id is not None else "not_posted")
        return True

    def seen_source(self, msg_id: int) -> bool:
        return msg_id in self.sources

    def mark_source(self, msg_id: int) -> None:
        self.sources.add(msg_id)


class FakeAlerts:
    """Stands in for solidus.alerts: records every alert instead of sending it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def notify_soon(self, client: Any, log: Any, key: str, text: str, **kwargs: Any) -> None:
        self.calls.append((key, text))


class FakeClient:
    def __init__(self, posts: tuple[SimpleNamespace, ...] = ()) -> None:
        self.source = {p.id: p for p in posts}
        self.sent: list[dict[str, Any]] = []
        self.fail_reply = False
        self.fail_all = 0
        self.handlers: list[tuple[Any, Any]] = []
        self.next_id = 500
        self.on_send: Any = None

    def _accept(self, record: dict[str, Any]) -> SimpleNamespace:
        if self.on_send:
            self.on_send()
        if self.fail_all:
            self.fail_all -= 1
            raise RuntimeError("SEND_FAILED")
        if self.fail_reply and record.get("reply_to") is not None:
            raise RuntimeError("REPLY_FAILED")
        self.next_id += 1
        record["id"] = self.next_id
        self.sent.append(record)
        return SimpleNamespace(id=self.next_id)

    async def send_message(self, chat: int, text: str, **kwargs: Any) -> SimpleNamespace:
        return self._accept(dict(kind="text", chat=chat, text=text, **kwargs))

    async def send_file(self, chat: int, file: Any, caption: Optional[str] = None, **kwargs: Any) -> Any:
        return self._accept(dict(kind="photo", chat=chat, file=file, caption=caption, **kwargs))

    async def get_entity(self, chat: int) -> SimpleNamespace:
        return SimpleNamespace(title="intake")

    async def get_messages(
        self, chat: int, ids: Any = None, limit: Optional[int] = None, min_id: int = 0, reverse: bool = False
    ) -> list[SimpleNamespace]:
        rows = sorted(self.source.values(), key=lambda m: m.id)
        if reverse:
            return [m for m in rows if m.id > min_id][:limit]
        return list(reversed(rows))[:limit]

    def add_event_handler(self, callback: Any, event: Any) -> None:
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback: Any, event: Any = None) -> int:
        before = len(self.handlers)
        self.handlers = [h for h in self.handlers if h[0] is not callback]
        return before - len(self.handlers)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = state_store.SendGuard()
        self.guard.registered = True  # never add a hook to the real shutdown
        patcher = patch.object(state_store, "SENDS", self.guard)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"SOLIDUS_DEST_CHAT": "-1005611057340"})
        env.start()
        self.addCleanup(env.stop)
        self.client = FakeClient()
        self.ledger = FakeLedger()
        self.formatter = FakeFormatter()
        self.chart = FakeChart()
        self.alerts = FakeAlerts()
        self.relay = self.make_relay(self.chart)

    def make_relay(self, chart: Any) -> relay.Relay:
        return relay.Relay(
            self.client,
            self.ledger,
            LOG,
            formatter=self.formatter,
            chart=chart,
            sender=sender,
            clock=lambda: NOW,
            alerts=self.alerts,
        )

    def handle(self, message: SimpleNamespace, reason: str = "live") -> str:
        return asyncio.run(self.relay.handle(message, reason))


class SignalTests(Base):
    def test_signal_posts_one_photo_with_the_house_text_as_caption(self) -> None:
        self.assertEqual(self.handle(msg(1, "SIG 1797283260000S")), relay.POSTED)
        self.assertEqual(len(self.client.sent), 1)
        sent = self.client.sent[0]
        self.assertEqual(sent["kind"], "photo")
        self.assertEqual(sent["chat"], -1005611057340)
        self.assertEqual(sent["caption"], "Signal 1797283260000S")
        self.assertEqual(sent["formatting_entities"], ["E1"])
        self.assertIsNone(sent["parse_mode"])
        self.assertTrue(sent["file"].name.endswith(".png"))
        self.assertEqual(sent["file"].getvalue(), b"\x89PNG fake")
        self.assertEqual(self.ledger.dest_msg_id("1797283260000S"), sent["id"])
        self.assertEqual(self.ledger.signals["1797283260000S"][3], "live")
        self.assertIn(1, self.ledger.sources)

    def test_chart_timeout_falls_back_to_text(self) -> None:
        self.relay = self.make_relay(FakeChart(delay=2.0))
        with patch.object(config, "CHART_TIMEOUT_SECONDS", 0.05):
            with self.assertLogs(LOG, "WARNING") as logs:
                self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.POSTED)
        self.assertEqual([s["kind"] for s in self.client.sent], ["text"])
        self.assertEqual(self.client.sent[0]["text"], "Signal 1000000000000B")
        self.assertTrue(any("[SOLIDUS CHART FALLBACK]" in line for line in logs.output))
        self.assertEqual(self.ledger.dest_msg_id("1000000000000B"), self.client.sent[0]["id"])

    def test_no_chart_image_or_no_chart_module_sends_text(self) -> None:
        self.relay = self.make_relay(FakeChart(png=None))
        self.handle(msg(1, "SIG 1000000000000B"))
        self.relay = self.make_relay(None)
        self.handle(msg(2, "SIG 1000000000001B"))
        self.assertEqual([s["kind"] for s in self.client.sent], ["text", "text"])

    def test_failed_photo_send_retries_as_text(self) -> None:
        self.client.fail_all = 1
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.POSTED)
        self.assertEqual([s["kind"] for s in self.client.sent], ["text"])

    def test_duplicate_intake_message_is_not_posted_twice(self) -> None:
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.HANDLED)
        self.assertEqual(len(self.client.sent), 1)

    def test_same_ref_in_a_second_message_is_not_posted_twice(self) -> None:
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(self.handle(msg(2, "SIG 1000000000000B")), relay.HANDLED)
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(self.ledger.sources, {1, 2})

    def test_unknown_text_is_ignored(self) -> None:
        for mid, text in enumerate(["hello members", "", "SIG", "🎯 SIGNAL ALERT but broken"], start=1):
            self.assertEqual(self.handle(msg(mid, text)), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        self.assertEqual(self.ledger.signals, {})
        self.assertEqual(self.ledger.sources, {1, 2, 3, 4})

    def test_stale_signal_is_recorded_but_not_posted(self) -> None:
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertEqual(self.handle(msg(1, "SIG 1000000000000B", age=601)), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        sig, posted_at, dest, _ = self.ledger.signals["1000000000000B"]
        self.assertEqual((posted_at, dest), (NOW - 601, None))
        self.assertTrue(any("[SOLIDUS STALE NOT POSTED] kind=signal" in line for line in logs.output))
        self.assertEqual(self.chart.calls, 0)

    def test_failed_send_is_not_marked_and_a_retry_posts_it(self) -> None:
        self.client.fail_all = 99
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.FAILED)
        self.assertEqual(self.ledger.sources, set())
        # write-ahead: the row is there, marked "failed" (the send raised), with no channel id
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "failed")
        self.assertIsNone(self.ledger.dest_msg_id("1000000000000B"))
        self.client.fail_all = 0
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.POSTED)
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "sent")


class UpdateTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.handle(msg(1, "SIG 1000000000000B"))
        self.handle(msg(2, "SIG 2000000000000S"))
        self.parent_a = self.ledger.dest_msg_id("1000000000000B")
        self.parent_b = self.ledger.dest_msg_id("2000000000000S")
        self.client.sent.clear()

    def test_update_replies_under_its_own_signal(self) -> None:
        self.assertEqual(self.handle(msg(3, "UPD 2000000000000S tp1")), relay.POSTED)
        self.assertEqual(self.handle(msg(4, "UPD 1000000000000B fill")), relay.POSTED)
        self.assertEqual(
            [(s["kind"], s["text"], s["reply_to"]) for s in self.client.sent],
            [("text", "tp1 2000000000000S", self.parent_b), ("text", "fill 1000000000000B", self.parent_a)],
        )
        self.assertEqual(self.client.sent[0]["formatting_entities"], ["E2"])
        self.assertEqual([p.ref for p in self.formatter.update_parents], ["2000000000000S", "1000000000000B"])
        self.assertIn(("2000000000000S", "tp1"), self.ledger.updates)

    def test_failed_reply_is_sent_without_reply_to(self) -> None:
        self.client.fail_reply = True
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B sl")), relay.POSTED)
        self.assertEqual([s["reply_to"] for s in self.client.sent], [None])

    def test_duplicate_ref_and_kind_is_not_posted_twice(self) -> None:
        self.handle(msg(3, "UPD 1000000000000B tp1"))
        self.assertEqual(self.handle(msg(4, "UPD 1000000000000B tp1")), relay.HANDLED)
        self.handle(msg(5, "UPD 1000000000000B tp2"))
        self.assertEqual([s["text"] for s in self.client.sent], ["tp1 1000000000000B", "tp2 1000000000000B"])

    def test_failed_update_send_is_retried_not_treated_as_duplicate(self) -> None:
        self.client.fail_all = 99
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B tp1")), relay.FAILED)
        self.client.fail_all = 0
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B tp1"), "catchup"), relay.POSTED)
        self.assertEqual(self.handle(msg(4, "UPD 1000000000000B tp1")), relay.HANDLED)
        self.assertEqual(len(self.client.sent), 1)

    def test_unknown_ref_is_skipped(self) -> None:
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertEqual(self.handle(msg(3, "UPD 9999999999999B tp1")), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        self.assertNotIn(("9999999999999B", "tp1"), self.ledger.updates)
        self.assertTrue(any("[SOLIDUS UPDATE UNKNOWN REF]" in line for line in logs.output))

    def test_stale_update_is_recorded_but_not_posted(self) -> None:
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B tp1", age=900)), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        self.assertEqual(self.ledger.updates[("1000000000000B", "tp1")][1], NOW - 900)

    def test_update_for_a_signal_never_posted_is_recorded_not_posted(self) -> None:
        self.handle(msg(3, "SIG 3000000000000B", age=700))  # stale: recorded with no channel message
        self.assertEqual(self.handle(msg(4, "UPD 3000000000000B fill")), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        self.assertIn(("3000000000000B", "fill"), self.ledger.updates)


class SenderTests(Base):
    def send(self, post: Any, reply_to: Optional[int] = None) -> Optional[int]:
        return asyncio.run(sender.send_post(self.client, post, reply_to=reply_to))

    def test_send_runs_inside_the_send_guard(self) -> None:
        seen: list[int] = []
        self.client.on_send = lambda: seen.append(self.guard.inflight)
        dest = self.send(sender.Post(text="hello", entities=["E"]), reply_to=7)
        self.assertEqual((dest, seen, self.guard.inflight), (501, [1], 0))
        sent = self.client.sent[0]
        self.assertEqual(
            (sent["reply_to"], sent["parse_mode"], sent["formatting_entities"]), (7, None, ["E"])
        )

    def test_caption_over_the_limit_goes_as_image_then_text(self) -> None:
        text = "x" * 1000 + "🔴" * 13  # 1026 UTF-16 units, 1013 code points
        self.assertEqual(sender.utf16_len(text), 1026)
        dest = self.send(sender.Post(text=text, entities=["E"], image_png=b"png"))
        self.assertEqual([s["kind"] for s in self.client.sent], ["photo", "text"])
        self.assertIsNone(self.client.sent[0]["caption"])
        self.assertEqual(self.client.sent[1]["text"], text)
        self.assertEqual(dest, self.client.sent[1]["id"])

    def test_caption_at_the_limit_stays_one_photo(self) -> None:
        self.send(sender.Post(text="x" * 1024, image_png=b"png"))
        self.assertEqual([s["kind"] for s in self.client.sent], ["photo"])

    def test_never_raises_and_returns_none(self) -> None:
        self.client.fail_all = 1
        with self.assertLogs("solidus", "WARNING") as logs:
            self.assertIsNone(self.send(sender.Post(text="hello")))
        self.assertTrue(any("[SOLIDUS SEND FAILED]" in line for line in logs.output))
        self.assertIsNone(self.send(sender.Post(text="")))
        self.assertEqual(self.client.sent, [])


class CatchUpTests(Base):
    def catchup(self, posts: tuple[SimpleNamespace, ...], checkpoint: Optional[int] = 10) -> relay.CatchUp:
        self.client.source = {p.id: p for p in posts}
        self.clock = SimpleNamespace(now=NOW)
        self.relay = relay.Relay(
            self.client,
            self.ledger,
            LOG,
            formatter=self.formatter,
            chart=None,
            sender=sender,
            clock=lambda: self.clock.now,
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        catchup = relay.CatchUp(
            self.client, self.relay, -100123, Path(self.tmp.name), LOG, clock=lambda: self.clock.now
        )
        catchup.checkpoint = checkpoint
        return catchup

    def test_posts_missed_alerts_in_order_and_moves_the_checkpoint(self) -> None:
        catchup = self.catchup(
            (msg(10, "SIG 1B"), msg(11, "SIG 2B"), msg(12, "noise"), msg(13, "UPD 2B fill"))
        )
        asyncio.run(catchup.run_pass())
        self.assertEqual([s["text"] for s in self.client.sent], ["Signal 2B", "fill 2B"])
        self.assertEqual((catchup.checkpoint, catchup.stored()), (13, 13))
        asyncio.run(catchup.run_pass())  # nothing new: nothing sent again
        self.assertEqual(len(self.client.sent), 2)

    def test_message_handled_live_is_not_posted_again(self) -> None:
        catchup = self.catchup((msg(11, "SIG 2B"),))
        asyncio.run(self.relay.handle(self.client.source[11], "live"))
        asyncio.run(catchup.run_pass())
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(catchup.checkpoint, 11)

    def test_failure_holds_the_checkpoint_then_retries(self) -> None:
        catchup = self.catchup((msg(11, "SIG 2B"), msg(12, "SIG 3B")))
        self.client.fail_all = 2  # photo-less: the text send fails, the relay does not retry it
        with self.assertLogs(LOG, "WARNING") as logs:
            asyncio.run(catchup.run_pass())
        self.assertEqual((self.client.sent, catchup.checkpoint, catchup.stored()), ([], 10, None))
        self.assertTrue(
            any("[SOLIDUS CATCHUP RETRY] source_msg=11 attempts=1" in line for line in logs.output)
        )
        self.client.fail_all = 0
        asyncio.run(catchup.run_pass())
        self.assertEqual([s["text"] for s in self.client.sent], ["Signal 2B", "Signal 3B"])
        self.assertEqual((catchup.checkpoint, catchup.failures), (12, {}))

    def test_gives_up_after_an_hour_and_records_the_signal(self) -> None:
        catchup = self.catchup((msg(11, "SIG 2B"), msg(12, "SIG 3B")))
        self.client.fail_all = 10**6
        with patch.object(config, "STALE_SECONDS", 10**9):  # isolate the give-up rule from the stale rule
            asyncio.run(catchup.run_pass())
            self.clock.now += relay.GIVE_UP_SECONDS - 1
            asyncio.run(catchup.run_pass())
            self.assertEqual(catchup.checkpoint, 10)
            self.clock.now += 1
            with self.assertLogs(LOG, "ERROR") as logs:
                asyncio.run(catchup.run_pass())
        self.assertTrue(any("[SOLIDUS GAVE UP] source_msg=11" in line for line in logs.output))
        self.assertEqual(self.ledger.dest_msg_id("2B"), None)
        self.assertIn("2B", self.ledger.signals)
        self.assertIn(11, self.ledger.sources)
        self.assertEqual(catchup.checkpoint, 11)  # past 11; 12 now fails for the first time and waits

    def test_first_start_begins_at_the_newest_intake_post(self) -> None:
        catchup = self.catchup((msg(40, "SIG 1B"), msg(41, "SIG 2B")), checkpoint=None)
        self.assertEqual(asyncio.run(catchup.start()), 41)
        self.assertEqual(catchup.stored(), 41)
        catchup.save(30)
        self.assertEqual(asyncio.run(catchup.start()), 30)  # the stored checkpoint wins

    def test_failing_pass_never_ends_the_loop(self) -> None:
        catchup = self.catchup((msg(11, "SIG 2B"),))
        sleeps: list[float] = []
        reads = {"n": 0}
        real = self.client.get_messages

        async def flaky(*args: Any, **kwargs: Any) -> Any:
            reads["n"] += 1
            if reads["n"] == 1:
                raise ConnectionError("read failed")
            return await real(*args, **kwargs)

        self.client.get_messages = flaky  # type: ignore[method-assign]

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        with self.assertLogs(LOG, "WARNING") as logs:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(catchup.run(sleep=sleep))
        self.assertTrue(any("[SOLIDUS CATCHUP PASS FAILED] ConnectionError" in line for line in logs.output))
        self.assertEqual(([s["text"] for s in self.client.sent], sleeps), (["Signal 2B"], [30, 30]))


class RunRelayTests(Base):
    def test_idles_without_a_source_chat(self) -> None:
        with patch.dict(os.environ, {"SOLIDUS_SOURCE_CHAT": ""}):
            with self.assertLogs(LOG, "WARNING") as logs:
                asyncio.run(relay.run_relay(SimpleNamespace(client=self.client), LOG, self.ledger))
        self.assertTrue(any("[SOLIDUS RELAY IDLE]" in line for line in logs.output))
        self.assertEqual(self.client.handlers, [])

    def test_live_handler_posts_and_a_restart_does_not_double_register(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_fmt = types.ModuleType("fake_solidus_formatter")
        for name in ("parse_alert", "format_signal", "format_update"):
            setattr(fake_fmt, name, getattr(self.formatter, name))
        owner = SimpleNamespace(client=self.client, DATA_DIR=Path(tmp.name), EMOJI_REGISTRY=None)

        async def scenario() -> None:
            first = asyncio.create_task(relay.run_relay(owner, LOG, self.ledger))
            await asyncio.sleep(0.05)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            self.assertEqual(self.client.handlers, [])  # a stopped relay leaves no handler behind
            second = asyncio.create_task(relay.run_relay(owner, LOG, self.ledger))
            await asyncio.sleep(0.05)
            try:
                self.assertEqual(len(self.client.handlers), 1)
                callback, event = self.client.handlers[0]
                self.assertIsInstance(event, events.NewMessage)
                owner.EMOJI_REGISTRY = "registry"  # loads after start: read at format time
                await callback(SimpleNamespace(message=msg(7, "SIG 7B", age=0)))
                await callback(SimpleNamespace(message=msg(7, "SIG 7B", age=0)))
            finally:
                second.cancel()
                await asyncio.gather(second, return_exceptions=True)

        with (
            patch.dict(os.environ, {"SOLIDUS_SOURCE_CHAT": "-100123"}),
            patch.dict(sys.modules, {"fake_solidus_formatter": fake_fmt}),
            patch.object(relay, "FORMATTER_MODULE", "fake_solidus_formatter"),
            patch.object(relay, "CHART_MODULE", "fake_solidus_chart_missing"),
            patch.object(relay, "_message_time", lambda message: None),
        ):
            asyncio.run(scenario())
        self.assertEqual([s["text"] for s in self.client.sent], ["Signal 7B"])
        self.assertEqual(self.formatter.registries, ["registry"])

    def test_missing_formatter_stops_the_relay_without_raising(self) -> None:
        owner = SimpleNamespace(client=self.client, DATA_DIR=Path(tempfile.gettempdir()))
        with (
            patch.dict(os.environ, {"SOLIDUS_SOURCE_CHAT": "-100123"}),
            patch.object(relay, "FORMATTER_MODULE", "fake_solidus_formatter_missing"),
            patch.object(relay, "CHART_MODULE", "fake_solidus_chart_missing"),
        ):
            with self.assertLogs(LOG, "WARNING") as logs:
                asyncio.run(relay.run_relay(owner, LOG, self.ledger))
        self.assertTrue(any("[SOLIDUS RELAY STOPPED]" in line for line in logs.output))


def real_ledger(test: unittest.TestCase) -> Any:
    from telegram_worker.solidus.ledger import Ledger

    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    ledger = Ledger(Path(tmp.name) / "solidus_ledger.sqlite3")
    test.addCleanup(ledger.close)
    return ledger


class WriteAheadTests(Base):
    """S2 and S5: a post Telegram accepted is never sent twice; a send that raised is retried from the
    ledger, also after a restart."""

    def restart(self) -> None:
        self.relay = self.make_relay(None)  # a new Relay: nothing kept in memory

    def test_ledger_error_after_an_accepted_send_never_posts_twice(self) -> None:
        self.ledger.fail_next["set_dest_msg"] = 1
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.POSTED)
        self.assertTrue(any("[SOLIDUS RECORD FAILED]" in line for line in logs.output))
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "sending")
        self.ledger.sources.clear()  # as if mark_source had failed too
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.HANDLED)
        self.assertEqual(self.handle(msg(2, "SIG 1000000000000B"), "live"), relay.HANDLED)
        self.assertEqual(len(self.client.sent), 1)
        # the id is kept in memory, written on the next message, and replies still thread under it
        self.assertEqual(self.ledger.dest_msg_id("1000000000000B"), self.client.sent[0]["id"])
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B fill")), relay.POSTED)
        self.assertEqual(self.client.sent[1]["reply_to"], self.client.sent[0]["id"])

    def test_restart_after_an_unrecorded_send_does_not_resend(self) -> None:
        self.ledger.fail_next["set_dest_msg"] = 1
        self.handle(msg(1, "SIG 1000000000000B"))
        self.restart()  # the process died before the id reached the ledger
        self.ledger.sources.clear()
        with self.assertLogs(LOG, "ERROR") as logs:
            self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.HANDLED)
        self.assertTrue(any("[SOLIDUS SEND AMBIGUOUS]" in line for line in logs.output))
        self.assertEqual(len(self.client.sent), 1)

    def test_crash_mid_send_is_ambiguous_and_not_resent(self) -> None:
        ledger = real_ledger(self)
        self.ledger = ledger
        self.relay = self.make_relay(None)
        self.client.on_send = lambda: (_ for _ in ()).throw(asyncio.CancelledError())  # killed mid-send
        with self.assertRaises(asyncio.CancelledError):
            self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(ledger.signal_status("1000000000000B"), "sending")
        self.client.on_send = None
        self.restart()
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.HANDLED)
        self.assertEqual(self.client.sent, [])

    def test_failed_status_write_after_a_failed_send_is_never_retried(self) -> None:
        self.client.fail_all = 99
        self.ledger.fail_next["set_signal_status"] = 1
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.FAILED)
        self.client.fail_all = 0
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.HANDLED)
        self.assertEqual(self.client.sent, [], "unknown outcome: at most once")

    def test_failed_update_is_retried_after_a_restart(self) -> None:
        ledger = real_ledger(self)
        self.ledger = ledger
        self.relay = self.make_relay(None)
        self.handle(msg(1, "SIG 1000000000000B"))
        self.client.fail_all = 2  # the reply and the plain resend
        self.assertEqual(self.handle(msg(2, "UPD 1000000000000B tp1")), relay.FAILED)
        self.assertEqual(ledger.update_status("1000000000000B", "tp1"), "failed")
        self.restart()
        self.assertEqual(self.handle(msg(2, "UPD 1000000000000B tp1"), "catchup"), relay.POSTED)
        self.assertEqual(
            [s["text"] for s in self.client.sent], ["Signal 1000000000000B", "tp1 1000000000000B"]
        )
        self.assertEqual(self.client.sent[1]["reply_to"], self.client.sent[0]["id"])
        self.assertEqual(ledger.update_status("1000000000000B", "tp1"), "sent")
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B tp1")), relay.HANDLED)
        self.assertEqual(len(self.client.sent), 2)

    def test_update_waits_while_its_signal_waits_for_a_retry(self) -> None:
        self.client.fail_all = 99
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(self.handle(msg(2, "UPD 1000000000000B fill")), relay.FAILED)
        self.assertNotIn(("1000000000000B", "fill"), self.ledger.updates)
        self.client.fail_all = 0
        self.handle(msg(1, "SIG 1000000000000B"), "catchup")
        self.assertEqual(self.handle(msg(2, "UPD 1000000000000B fill"), "catchup"), relay.POSTED)
        self.assertEqual(self.client.sent[1]["reply_to"], self.client.sent[0]["id"])

    def test_signal_row_exists_before_the_send(self) -> None:
        seen: list[Optional[str]] = []
        self.client.on_send = lambda: seen.append(self.ledger.signal_status("1000000000000B"))
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(seen, ["sending"])
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "sent")

    def test_send_and_its_record_share_one_send_guard(self) -> None:
        seen: list[int] = []
        real = self.ledger.set_dest_msg

        def spy(ref: str, dest: int) -> None:
            seen.append(self.guard.inflight)
            real(ref, dest)

        self.ledger.set_dest_msg = spy  # type: ignore[method-assign]
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(seen, [1], "a SIGTERM drain waits for the record write too")
        self.assertEqual(self.guard.inflight, 0)

    def test_shutdown_leaves_no_sending_row_for_a_post_never_started(self) -> None:
        self.guard.closing = True  # SIGTERM: new sends wait for the process to exit

        async def scenario() -> None:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.relay.handle(msg(1, "SIG 1000000000000B"), "live"), 0.3)

        asyncio.run(scenario())
        self.assertIsNone(self.ledger.signal_status("1000000000000B"), "after a restart it is still posted")
        self.assertEqual(self.client.sent, [])

    def test_give_up_marks_a_failed_signal_not_posted(self) -> None:
        self.client.fail_all = 99
        self.handle(msg(1, "SIG 1000000000000B"))
        asyncio.run(self.relay.give_up(msg(1, "SIG 1000000000000B")))
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "not_posted")
        self.client.fail_all = 0
        self.assertEqual(self.handle(msg(2, "SIG 1000000000000B")), relay.HANDLED)
        self.assertEqual(self.client.sent, [])


class OffLoopTests(Base):
    """S3: every ledger call from the relay runs in a worker thread, never on the event loop."""

    def test_ledger_calls_run_off_the_loop_thread(self) -> None:
        threads: list[tuple[str, int]] = []
        for name in ("seen_source", "mark_source", "signal_status", "record_signal", "set_dest_msg"):
            real = getattr(self.ledger, name)

            def spy(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
                threads.append((_name, threading.get_ident()))
                return _real(*args, **kwargs)

            setattr(self.ledger, name, spy)
        loop_thread = threading.get_ident()  # asyncio.run runs the loop in this thread
        self.handle(msg(1, "SIG 1000000000000B"))
        self.assertEqual(
            {n for n, _ in threads},
            {"seen_source", "mark_source", "signal_status", "record_signal", "set_dest_msg"},
        )
        self.assertTrue(all(ident != loop_thread for _, ident in threads), threads)


class ZeroStopAndCloseTests(Base):
    def test_zero_stop_signal_is_recorded_and_logged_not_posted(self) -> None:
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertEqual(self.handle(msg(1, "ZERO 1000000000000B")), relay.HANDLED)
        self.assertEqual(self.client.sent, [])
        self.assertTrue(any("[SOLIDUS ZERO STOP NOT POSTED]" in line for line in logs.output))
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "not_posted")
        self.assertEqual(self.chart.calls, 0)
        self.assertEqual(self.handle(msg(2, "UPD 1000000000000B cancel")), relay.HANDLED)
        self.assertEqual(self.client.sent, [], "no update under a signal members never saw")

    def test_close_replies_under_its_signal_with_the_target_reached(self) -> None:
        self.handle(msg(1, "SIG 1000000000000B"))
        self.handle(msg(2, "UPD 1000000000000B tp1"))
        self.formatter.update_kwargs.clear()
        self.assertEqual(self.handle(msg(3, "UPD 1000000000000B close")), relay.POSTED)
        self.assertEqual(self.client.sent[-1]["reply_to"], self.client.sent[0]["id"])
        self.assertEqual(self.formatter.update_kwargs, [{"after_tp": None}])  # fake ledger has no trade()

    def test_close_with_the_real_formatter_and_ledger(self) -> None:
        from telegram_worker.solidus import formatter

        ledger = real_ledger(self)
        r = relay.Relay(
            self.client, ledger, LOG, chart=None, sender=sender, clock=time.time, alerts=self.alerts
        )
        ref = "1797283260000S"
        signal = (
            "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3664.550\n"
            "🛑 SL: 3668.430 (38.8 pips)\n\n✅ TP1: 3661.640 (29.1 pips, 0.75R)\n"
            "✅ TP2: 3658.730 (58.2 pips, 1.5R)\n✅ TP3: 3652.910 (116.4 pips, 3R)\n\n"
            "Trade responsibly! 📈\n\n🔑 Ref: " + ref
        )
        texts = [
            signal,
            "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3664.550. Tracking has started.\n\n🔑 Ref: " + ref,
            "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3661.640 (+29.1 pips)\n\n"
            "Consider moving SL to break even 🔒\n\n🔑 Ref: " + ref,
            "⏹ TRADE CLOSED — XAUUSD\n\nRemaining position stopped at 3668.430 after TP1.\n\n🔑 Ref: " + ref,
        ]
        now = datetime.now(timezone.utc)
        for i, text in enumerate(texts, 1):
            self.assertEqual(
                asyncio.run(r.handle(SimpleNamespace(id=i, message=text, date=now), "live")), relay.POSTED
            )
        close = self.client.sent[-1]
        self.assertEqual(close["reply_to"], self.client.sent[0]["id"])
        self.assertEqual(
            close["text"].split("\n"),
            ["⛔️ TRADE CLOSED", "Stopped after TP1 · result stays TP1", "", "⭐ t.me/SolidusEngine"],
        )
        row = ledger.trade(ref)
        self.assertEqual((row.state, row.result_r, row.stopped), ("tp1", 0.75, True))
        self.assertEqual(ledger.open_trades(), [], "a closed trade is no longer open")
        self.assertIsInstance(formatter.parse_alert(texts[-1]), Update)


class FloodWaitTests(Base):
    """S7: a flood wait over FLOODWAIT_INLINE_SECONDS is never slept inside the SENDS guard."""

    def flood(self, seconds: int, times: int = 1) -> list[tuple[float, int]]:
        from telethon.errors import FloodWaitError

        calls = {"n": 0}
        accept = self.client._accept

        def maybe_flood(record: dict[str, Any]) -> SimpleNamespace:
            calls["n"] += 1
            if calls["n"] <= times:
                raise FloodWaitError(request=None, capture=seconds)
            return accept(record)

        self.client._accept = maybe_flood  # type: ignore[method-assign]
        sleeps: list[tuple[float, int]] = []
        real_sleep = asyncio.sleep

        async def spy(delay: float, *args: Any) -> None:
            sleeps.append((delay, self.guard.inflight))
            await real_sleep(0)

        patcher = patch.object(sender.asyncio, "sleep", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sleeps

    def test_long_wait_fails_fast_outside_the_guard(self) -> None:
        sleeps = self.flood(5)
        with self.assertLogs("solidus", "WARNING") as logs:
            self.assertIsNone(asyncio.run(sender.send_post(self.client, sender.Post(text="x"))))
        self.assertEqual(sleeps, [], "not slept at all: the catch-up retries")
        self.assertEqual(self.guard.inflight, 0)
        self.assertTrue(any("not_slept=True" in line and "wait=6s" in line for line in logs.output))

    def test_long_wait_with_a_budget_sleeps_with_the_guard_released(self) -> None:
        sleeps = self.flood(5)
        dest = asyncio.run(sender.send_post(self.client, sender.Post(text="x"), max_flood_sleep=120))
        self.assertEqual(dest, 501)
        self.assertEqual(sleeps, [(6, 0)], "slept once, with no send in flight")

    def test_short_wait_is_slept_in_place(self) -> None:
        sleeps = self.flood(1)
        self.assertEqual(asyncio.run(sender.send_post(self.client, sender.Post(text="x"))), 501)
        self.assertEqual(sleeps, [(2, 1)])

    def test_relay_signal_hit_by_a_long_flood_is_retried_by_the_catch_up(self) -> None:
        self.flood(30, times=2)  # the photo and the text fallback
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B")), relay.FAILED)
        self.assertEqual(self.ledger.signal_status("1000000000000B"), "failed")
        self.assertEqual(self.handle(msg(1, "SIG 1000000000000B"), "catchup"), relay.POSTED)
        self.assertEqual(len(self.client.sent), 1)


class AlertWiringTests(Base):
    """S9: who gets told, and when."""

    def test_three_chart_fallbacks_in_a_row_alert_once_per_streak(self) -> None:
        self.relay = self.make_relay(FakeChart(png=None))
        for i in range(1, 3):
            self.handle(msg(i, f"SIG {i}000000000000B"))
        self.assertEqual(self.alerts.calls, [])
        self.handle(msg(3, "SIG 3000000000000B"))
        self.assertEqual([k for k, _ in self.alerts.calls], ["chart_fallback"])
        self.relay.chart = FakeChart()
        self.handle(msg(4, "SIG 4000000000000B"))
        self.assertEqual(self.relay.chart_fallbacks, 0, "a chart that works resets the streak")

    def test_gave_up_alerts_the_owner(self) -> None:
        self.client.source = {11: msg(11, "SIG 2B")}
        clock = SimpleNamespace(now=NOW)
        self.relay = relay.Relay(
            self.client,
            self.ledger,
            LOG,
            formatter=self.formatter,
            sender=sender,
            clock=lambda: clock.now,
            alerts=self.alerts,
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        catchup = relay.CatchUp(
            self.client, self.relay, -100123, Path(tmp.name), LOG, clock=lambda: clock.now
        )
        catchup.checkpoint = 10
        self.client.fail_all = 10**6
        with patch.object(config, "STALE_SECONDS", 10**9):
            asyncio.run(catchup.run_pass())
            clock.now += relay.GIVE_UP_SECONDS
            asyncio.run(catchup.run_pass())
        self.assertEqual([k for k, _ in self.alerts.calls], ["gave_up:11"])

    def run_relay_with(self, client: Any, alerts: FakeAlerts) -> list[str]:
        owner = SimpleNamespace(client=client, DATA_DIR=Path(tempfile.gettempdir()))
        sleeps: list[float] = []

        async def stop_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            raise asyncio.CancelledError

        fake_alerts_module = types.ModuleType("fake_solidus_alerts")
        fake_alerts_module.notify_soon = alerts.notify_soon  # type: ignore[attr-defined]
        with (
            patch.dict(os.environ, {"SOLIDUS_SOURCE_CHAT": "-100123"}),
            patch.dict(sys.modules, {"fake_solidus_alerts": fake_alerts_module}),
            patch.object(relay, "ALERTS_MODULE", "fake_solidus_alerts"),
            patch.object(relay, "CHART_MODULE", "fake_solidus_chart_missing"),
            patch.object(relay.asyncio, "sleep", stop_sleep),
        ):
            try:
                asyncio.run(relay.run_relay(owner, LOG, self.ledger))
            except asyncio.CancelledError:
                pass
        return [str(s) for s in sleeps]

    def test_unresolvable_destination_alerts_and_retries_slowly(self) -> None:
        async def get_entity(chat: int) -> Any:
            if chat == config.dest_chat():
                raise ValueError("Could not find the input entity for PeerChannel")
            return SimpleNamespace(title="intake")

        self.client.get_entity = get_entity  # type: ignore[method-assign]
        with self.assertLogs(LOG, "WARNING") as logs:
            sleeps = self.run_relay_with(self.client, self.alerts)
        self.assertEqual([k for k, _ in self.alerts.calls], ["dest_unresolvable"])
        self.assertEqual(sleeps, [str(relay.DEST_RETRY_SECONDS)])
        self.assertTrue(any("[SOLIDUS DEST UNRESOLVED]" in line for line in logs.output))
        self.assertEqual(self.client.handlers, [], "no live handler while the channel is unknown")

    def test_unresolvable_intake_alerts_and_stops(self) -> None:
        async def get_entity(chat: int) -> Any:
            raise ValueError("Could not find the input entity for PeerChannel(channel_id=123)")

        self.client.get_entity = get_entity  # type: ignore[method-assign]
        with self.assertLogs(LOG, "WARNING") as logs:
            self.run_relay_with(self.client, self.alerts)
        self.assertEqual([k for k, _ in self.alerts.calls], ["intake_unresolvable"])
        self.assertTrue(any("[SOLIDUS RELAY STOPPED]" in line for line in logs.output))


class StartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.owner = SimpleNamespace(client=object(), DATA_DIR=Path(self.tmp.name))
        self.started: list[str] = []

    def supervised(self, name: str, start: Any) -> str:
        self.started.append(name)
        return "task:" + name

    def fake_modules(self) -> dict[str, types.ModuleType]:
        ledger_mod = types.ModuleType("telegram_worker.solidus.ledger")
        ledger_mod.Ledger = lambda path: SimpleNamespace(path=path)  # type: ignore[attr-defined]
        schedule_mod = types.ModuleType("telegram_worker.solidus.schedule")

        async def run_schedule(client: Any, log: Any, ledger: Any) -> None:
            return None

        schedule_mod.run_schedule = run_schedule  # type: ignore[attr-defined]
        return {ledger_mod.__name__: ledger_mod, schedule_mod.__name__: schedule_mod}

    def test_off_switch_starts_nothing(self) -> None:
        with patch.dict(os.environ, {"SOLIDUS_ENABLED": "", "SOLIDUS_SCHEDULE": "1"}):
            with self.assertLogs(LOG, "WARNING") as logs:
                self.assertIsNone(solidus_main.start(self.owner, LOG, self.supervised))
        self.assertEqual(self.started, [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("[SOLIDUS OFF]", logs.output[0])
        self.assertFalse(hasattr(self.owner, solidus_main.LEDGER_ATTR))

    def test_on_starts_relay_and_schedule_when_asked(self) -> None:
        with patch.dict(sys.modules, self.fake_modules()):
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": ""}):
                solidus_main.start(self.owner, LOG, self.supervised)
            self.assertEqual(self.started, ["solidus_relay"])
            self.assertEqual(getattr(self.owner, solidus_main.RELAY_TASK_ATTR), "task:solidus_relay")
            ledger = getattr(self.owner, solidus_main.LEDGER_ATTR)
            self.assertEqual(ledger.path, Path(self.tmp.name) / "solidus_ledger.sqlite3")
            self.started.clear()
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": "1"}):
                solidus_main.start(self.owner, LOG, self.supervised)
            self.assertEqual(self.started, ["solidus_relay", "solidus_schedule"])

    def test_on_logs_the_chat_ids_once(self) -> None:
        with patch.dict(sys.modules, self.fake_modules()):
            env = {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": "", "SOLIDUS_SOURCE_CHAT": "-100777"}
            with patch.dict(os.environ, env), self.assertLogs(LOG, "WARNING") as logs:
                solidus_main.start(self.owner, LOG, self.supervised)
        lines = [line for line in logs.output if "[SOLIDUS CHAT IDS]" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("dest=-1005611057340", lines[0])
        self.assertIn("source=-100777", lines[0])

    def test_start_failure_after_the_switch_alerts_the_owner(self) -> None:
        calls: list[str] = []
        broken = {"telegram_worker.solidus.ledger": None}

        async def scenario() -> None:
            with patch.object(
                solidus_main_alerts(), "notify_soon", lambda client, log, key, text, **kw: calls.append(key)
            ):
                solidus_main.start(self.owner, LOG, self.supervised)

        with patch.dict(sys.modules, broken):
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": ""}):
                with self.assertLogs(LOG, "WARNING"):
                    asyncio.run(scenario())
        self.assertEqual(calls, ["start_failed:relay"])

    def test_off_sends_no_alert(self) -> None:
        calls: list[str] = []
        with patch.object(solidus_main_alerts(), "notify_soon", lambda *a, **k: calls.append("x")):
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": ""}), self.assertLogs(LOG, "WARNING"):
                solidus_main.start(self.owner, LOG, self.supervised)
        self.assertEqual(calls, [])

    def test_a_failing_import_does_not_raise(self) -> None:
        broken = {"telegram_worker.solidus.ledger": None}  # None in sys.modules makes the import fail
        with patch.dict(sys.modules, broken):
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": "1"}):
                with self.assertLogs(LOG, "WARNING") as logs:
                    solidus_main.start(self.owner, LOG, self.supervised)
        self.assertEqual(self.started, [])
        self.assertTrue(any("[SOLIDUS START FAILED] part=relay" in line for line in logs.output))

    def test_a_broken_scheduler_leaves_the_relay_running(self) -> None:
        modules = self.fake_modules()
        modules["telegram_worker.solidus.schedule"] = None  # type: ignore[assignment]
        with patch.dict(sys.modules, modules):
            with patch.dict(os.environ, {"SOLIDUS_ENABLED": "1", "SOLIDUS_SCHEDULE": "1"}):
                with self.assertLogs(LOG, "WARNING") as logs:
                    solidus_main.start(self.owner, LOG, self.supervised)
        self.assertEqual(self.started, ["solidus_relay"])
        self.assertTrue(any("[SOLIDUS START FAILED] part=schedule" in line for line in logs.output))

    def test_worker_hook_is_guarded_and_sits_after_the_samgtrades_relay(self) -> None:
        source = (ROOT / "telegram_worker" / "worker_fixed.py").read_text(encoding="utf-8")
        samg = source.index('"samgtrades_relay", lambda: run_wholechat(owner_module, log)')
        hook = source.index("from telegram_worker.solidus.main import start as start_solidus")
        owner_routes = source.index("from telegram_worker.owner_routes import run_owner_requested_routes")
        self.assertLess(samg, hook)
        self.assertLess(hook, owner_routes)
        block = source[samg:owner_routes]
        self.assertIn("    try:", block)
        self.assertIn("start_solidus(owner_module, log, supervised)", block)
        self.assertIn('log.warning(f"[SOLIDUS START FAILED] {type(exc).__name__}: {exc}")', block)
        self.assertEqual(source.count("telegram_worker.solidus"), 1)


def solidus_main_alerts() -> Any:
    from telegram_worker.solidus import alerts

    return alerts


if __name__ == "__main__":
    unittest.main()
