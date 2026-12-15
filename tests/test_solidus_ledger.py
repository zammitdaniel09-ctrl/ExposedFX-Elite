"""Solidus ledger: round trips, duplicates, day/week/open views and the result convention."""

from __future__ import annotations

import datetime as dt
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Load the package without running a production worker (same pattern as the other worker tests).
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]

from telegram_worker.solidus import ledger as ledger_mod  # noqa: E402
from telegram_worker.solidus.ledger import Ledger, TradeRow, default_path  # noqa: E402
from telegram_worker.solidus.types import Signal, Update  # noqa: E402

UTC = dt.timezone.utc


def ts(day: int, hour: int, minute: int = 0) -> float:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp()


def sig(ref: str, *, side: str = "SELL", entry: float = 3664.55, rr3: float = 3.0) -> Signal:
    return Signal(
        ref=ref,
        side=side,
        symbol="XAUUSD",
        timeframe="3",
        entry=entry,
        sl=3668.43,
        tp1=3661.64,
        tp2=3658.73,
        tp3=3652.91,
        sl_pips=38.8,
        tp_pips=(29.1, 58.2, round(38.8 * rr3, 1)),
        tp_rr=(0.75, 1.5, rr3),
    )


class LedgerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "solidus_ledger.sqlite3"
        self.ledger = Ledger(self.path)

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()

    def add(self, ref: str, posted: float, *updates: tuple[str, float], **kw: float) -> None:
        self.assertTrue(self.ledger.record_signal(sig(ref, **kw), posted_at=posted, dest_msg_id=None))
        for kind, at in updates:
            pips = {"tp1": 29.1, "tp2": 58.2, "tp3": 116.4, "sl": -38.8}.get(kind)
            self.assertTrue(self.ledger.record_update(Update(ref, kind, 1.0, pips), at=at, dest_msg_id=None))

    def row(self, ref: str, day: int = 14) -> TradeRow:
        rows = {r.signal.ref: r for r in self.ledger.day(dt.date(2026, 12, day))}
        return rows[ref]


class RoundTrips(LedgerCase):
    def test_creates_file_and_parent_folder(self) -> None:
        self.assertTrue(self.path.exists())

    def test_signal_round_trip(self) -> None:
        original = sig("1797283260000S", rr3=3.23)
        self.assertTrue(self.ledger.record_signal(original, posted_at=ts(14, 9), dest_msg_id=55))
        self.assertEqual(self.ledger.get_signal("1797283260000S"), original)
        self.assertEqual(self.ledger.dest_msg_id("1797283260000S"), 55)

    def test_unknown_ref(self) -> None:
        self.assertIsNone(self.ledger.get_signal("nope"))
        self.assertIsNone(self.ledger.dest_msg_id("nope"))

    def test_set_dest_msg(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None)
        self.assertIsNone(self.ledger.dest_msg_id("A"))
        self.ledger.set_dest_msg("A", 99)
        self.assertEqual(self.ledger.dest_msg_id("A"), 99)

    def test_duplicate_signal_returns_false_and_keeps_first(self) -> None:
        self.assertTrue(self.ledger.record_signal(sig("A", entry=1.0), posted_at=ts(14, 9), dest_msg_id=1))
        self.assertFalse(self.ledger.record_signal(sig("A", entry=2.0), posted_at=ts(14, 10), dest_msg_id=2))
        self.assertEqual(self.ledger.get_signal("A").entry, 1.0)
        self.assertEqual(self.ledger.dest_msg_id("A"), 1)

    def test_duplicate_update_returns_false(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None)
        self.assertTrue(
            self.ledger.record_update(Update("A", "fill", 3664.55), at=ts(14, 9, 3), dest_msg_id=7)
        )
        self.assertFalse(
            self.ledger.record_update(Update("A", "fill", 3664.55), at=ts(14, 9, 9), dest_msg_id=8)
        )
        self.assertTrue(
            self.ledger.record_update(Update("A", "tp1", 3661.64, 29.1), at=ts(14, 9, 9), dest_msg_id=9)
        )
        self.assertEqual(self.row("A").filled_at, ts(14, 9, 3))

    def test_source_ids(self) -> None:
        self.assertFalse(self.ledger.seen_source(10))
        self.ledger.mark_source(10)
        self.ledger.mark_source(10)
        self.assertTrue(self.ledger.seen_source(10))
        self.assertFalse(self.ledger.seen_source(11))

    def test_survives_restart_and_second_instance(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)))
        self.ledger.mark_source(5)
        self.ledger.close()
        again = Ledger(self.path)
        other = Ledger(self.path)
        try:
            self.assertFalse(again.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None))
            self.assertTrue(other.seen_source(5))
            self.assertEqual(again.day(dt.date(2026, 12, 14))[0].state, "open")
            self.assertTrue(
                other.record_update(Update("A", "sl", 1.0, -38.8), at=ts(14, 10), dest_msg_id=None)
            )
            self.assertEqual(again.day(dt.date(2026, 12, 14))[0].state, "stopped")
        finally:
            other.close()
            self.ledger = again

    def test_threads_share_one_ledger(self) -> None:
        def work(n: int) -> None:
            for i in range(20):
                self.ledger.record_signal(sig(f"{n}-{i}"), posted_at=ts(14, 9) + i, dest_msg_id=None)
                self.ledger.mark_source(n * 100 + i)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.ledger.day(dt.date(2026, 12, 14))), 80)

    def test_default_path_uses_data_dir(self) -> None:
        import os

        old = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name
        try:
            self.assertEqual(default_path(), Path(self.tmp.name) / "solidus_ledger.sqlite3")
        finally:
            if old is None:
                del os.environ["DATA_DIR"]
            else:
                os.environ["DATA_DIR"] = old


class Views(LedgerCase):
    def test_day_is_utc_bounded_and_ordered(self) -> None:
        self.add("LATE", ts(14, 23, 59))
        self.add("EARLY", ts(14, 0, 0))
        self.add("PREV", ts(13, 23, 59))
        self.add("NEXT", ts(15, 0, 0))
        self.assertEqual([r.signal.ref for r in self.ledger.day(dt.date(2026, 12, 14))], ["EARLY", "LATE"])

    def test_day_includes_updates_after_midnight(self) -> None:
        self.add("A", ts(14, 23, 0), ("fill", ts(14, 23, 30)), ("tp2", ts(15, 1, 0)))
        self.assertEqual(self.row("A").state, "tp2")

    def test_week(self) -> None:
        for day in (13, 14, 18, 20, 21):
            self.add(f"D{day}", ts(day, 12))
        self.assertEqual(
            [r.signal.ref for r in self.ledger.week(dt.date(2026, 12, 14))], ["D14", "D18", "D20"]
        )

    def test_open_trades(self) -> None:
        self.add("PENDING", ts(14, 1))
        self.add("OPEN", ts(14, 2), ("fill", ts(14, 2, 3)))
        self.add("RUN1", ts(14, 3), ("fill", ts(14, 3, 3)), ("tp1", ts(14, 3, 9)))
        self.add("RUN2", ts(14, 4), ("fill", ts(14, 4, 3)), ("tp1", ts(14, 4, 6)), ("tp2", ts(14, 4, 9)))
        self.add("DONE3", ts(14, 5), ("fill", ts(14, 5, 3)), ("tp1", ts(14, 5, 6)), ("tp3", ts(14, 5, 9)))
        self.add("STOP", ts(14, 6), ("fill", ts(14, 6, 3)), ("sl", ts(14, 6, 9)))
        self.add("STOP1", ts(14, 7), ("fill", ts(14, 7, 3)), ("tp1", ts(14, 7, 6)), ("sl", ts(14, 7, 9)))
        self.add("CANCEL", ts(14, 8), ("cancel", ts(14, 8, 3)))
        self.add("OLD", ts(10, 8), ("fill", ts(10, 8, 3)))
        self.assertEqual([r.signal.ref for r in self.ledger.open_trades()], ["OLD", "OPEN", "RUN1", "RUN2"])

    def test_open_trades_empty(self) -> None:
        self.assertEqual(self.ledger.open_trades(), [])


class ResultConvention(LedgerCase):
    def check(
        self, ref: str, state: str, tp_hit: int, stopped: bool, pips: float | None, r: float | None
    ) -> None:
        row = self.row(ref)
        self.assertEqual(
            (row.state, row.tp_hit, row.stopped, row.result_pips, row.result_r),
            (state, tp_hit, stopped, pips, r),
        )

    def test_pending(self) -> None:
        self.add("A", ts(14, 9))
        self.check("A", "pending", 0, False, None, None)
        self.assertIsNone(self.row("A").filled_at)

    def test_open(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)))
        self.check("A", "open", 0, False, None, None)

    def test_tp1_running(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)), ("tp1", ts(14, 9, 6)))
        self.check("A", "tp1", 1, False, 29.1, 0.75)

    def test_tp2(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)), ("tp1", ts(14, 9, 6)), ("tp2", ts(14, 9, 9)))
        self.check("A", "tp2", 2, False, 58.2, 1.5)

    def test_tp3_uses_signal_own_r(self) -> None:
        self.add(
            "A", ts(14, 9), ("fill", ts(14, 9, 3)), ("tp1", 1), ("tp2", 2), ("tp3", ts(14, 9, 12)), rr3=3.23
        )
        self.check("A", "tp3", 3, False, round(38.8 * 3.23, 1), 3.23)
        self.assertEqual(self.row("A").closed_at, ts(14, 9, 12))

    def test_stopped_no_target_is_minus_one_r(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)), ("sl", ts(14, 9, 9)))
        self.check("A", "stopped", 0, True, -38.8, -1.0)

    def test_stopped_after_tp1_counts_tp1(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)), ("tp1", ts(14, 9, 6)), ("sl", ts(14, 9, 9)))
        self.check("A", "tp1", 1, True, 29.1, 0.75)

    def test_stopped_after_tp2_counts_tp2(self) -> None:
        self.add("A", ts(14, 9), ("fill", 1), ("tp1", 2), ("tp2", 3), ("sl", ts(14, 9, 9)))
        self.check("A", "tp2", 2, True, 58.2, 1.5)

    def test_cancelled_has_no_result(self) -> None:
        self.add("A", ts(14, 9), ("cancel", ts(14, 9, 30)))
        self.check("A", "cancelled", 0, False, None, None)
        self.assertEqual(self.row("A").cancelled_at, ts(14, 9, 30))

    def test_target_without_fill_alert_implies_fill(self) -> None:
        self.add("A", ts(14, 9), ("tp1", ts(14, 9, 6)))
        row = self.row("A")
        self.assertEqual((row.state, row.filled_at), ("tp1", ts(14, 9, 6)))

    def test_missing_signal_ratios_fall_back_to_engine_defaults(self) -> None:
        bare = Signal("B", "BUY", "XAUUSD", "3", 1, 0, 2, 3, 4, 10.0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
        self.ledger.record_signal(bare, posted_at=ts(14, 9), dest_msg_id=None)
        self.ledger.record_update(Update("B", "tp2", 3.0, 15.0), at=ts(14, 9, 9), dest_msg_id=None)
        self.check("B", "tp2", 2, False, 15.0, 1.5)


class Close(LedgerCase):
    """The engine's optional TRADE CLOSED alert: final, result unchanged."""

    def test_close_after_tp1_is_final_and_keeps_tp1(self) -> None:
        self.add("A", ts(14, 9), ("fill", ts(14, 9, 3)), ("tp1", ts(14, 9, 6)), ("close", ts(14, 9, 9)))
        row = self.row("A")
        self.assertEqual((row.state, row.tp_hit, row.stopped), ("tp1", 1, True))
        self.assertEqual((row.result_pips, row.result_r), (29.1, 0.75))
        self.assertEqual((row.closed_at, row.stopped_at), (ts(14, 9, 9), ts(14, 9, 9)))
        self.assertEqual(self.ledger.open_trades(), [])

    def test_close_after_tp2_keeps_tp2(self) -> None:
        self.add("A", ts(14, 9), ("fill", 1), ("tp1", 2), ("tp2", 3), ("close", ts(14, 9, 9)))
        row = self.row("A")
        self.assertEqual((row.state, row.result_r, row.stopped), ("tp2", 1.5, True))

    def test_close_with_no_target_on_record_invents_no_result(self) -> None:
        self.add("A", ts(14, 9), ("fill", 1), ("close", ts(14, 9, 9)))
        row = self.row("A")
        self.assertEqual((row.state, row.result_pips, row.result_r), ("closed", None, None))
        self.assertEqual(self.ledger.open_trades(), [])

    def test_trade_lookup(self) -> None:
        self.add("A", ts(14, 9), ("fill", 1), ("tp1", 2))
        self.assertEqual(self.ledger.trade("A").tp_hit, 1)
        self.assertIsNone(self.ledger.trade("nope"))


class SendStatus(LedgerCase):
    """Write-ahead send status (S2, S5)."""

    def test_defaults_follow_the_channel_id(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=5)
        self.ledger.record_signal(sig("B"), posted_at=ts(14, 9), dest_msg_id=None)
        self.assertEqual(
            (self.ledger.signal_status("A"), self.ledger.signal_status("B")), ("sent", "not_posted")
        )
        self.assertIsNone(self.ledger.signal_status("nope"))

    def test_signal_status_lifecycle(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None, status="sending")
        self.assertEqual(self.ledger.signal_status("A"), "sending")
        self.ledger.set_signal_status("A", "failed")
        self.assertEqual(self.ledger.signal_status("A"), "failed")
        self.ledger.set_dest_msg("A", 77)
        self.assertEqual((self.ledger.signal_status("A"), self.ledger.dest_msg_id("A")), ("sent", 77))

    def test_update_status_lifecycle(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=1)
        self.assertIsNone(self.ledger.update_status("A", "fill"))
        self.assertTrue(
            self.ledger.record_update(
                Update("A", "fill", 1.0), at=ts(14, 9, 3), dest_msg_id=None, status="sending"
            )
        )
        self.assertEqual(self.ledger.update_status("A", "fill"), "sending")
        self.ledger.set_update_status("A", "fill", "failed")
        self.assertEqual(self.ledger.update_status("A", "fill"), "failed")
        self.ledger.set_update_dest("A", "fill", 9)
        self.assertEqual(self.ledger.update_status("A", "fill"), "sent")
        dest = self.ledger.db.execute("SELECT dest_msg_id FROM updates WHERE ref='A'").fetchone()[0]
        self.assertEqual(dest, 9)

    def test_status_survives_a_restart(self) -> None:
        self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None, status="failed")
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.assertEqual(self.ledger.signal_status("A"), "failed")

    def test_old_file_without_status_column_is_migrated(self) -> None:
        self.ledger.close()
        old = Path(self.tmp.name) / "old.sqlite3"
        conn = sqlite3.connect(old)
        conn.execute(
            "CREATE TABLE signals (ref TEXT PRIMARY KEY, data TEXT NOT NULL, posted_at REAL NOT NULL,"
            " dest_msg_id INTEGER, source TEXT NOT NULL DEFAULT 'live')"
        )
        conn.execute(
            "CREATE TABLE updates (ref TEXT NOT NULL, kind TEXT NOT NULL, price REAL, pips REAL,"
            " at REAL NOT NULL, dest_msg_id INTEGER, PRIMARY KEY (ref, kind))"
        )
        data = '{"ref":"A","side":"SELL","symbol":"XAUUSD","timeframe":"3","entry":1,"sl":2,"tp1":0.5,'
        data += '"tp2":0.4,"tp3":0.3,"sl_pips":10,"tp_pips":[1,2,3],"tp_rr":[0.75,1.5,3]}'
        conn.execute("INSERT INTO signals VALUES ('A', ?, ?, 12, 'live')", (data, ts(14, 9)))
        conn.execute(
            "INSERT INTO signals VALUES ('B', ?, ?, NULL, 'live')", (data.replace('"A"', '"B"'), ts(14, 9))
        )
        conn.execute("INSERT INTO updates VALUES ('A', 'fill', 1, NULL, ?, NULL)", (ts(14, 9, 3),))
        conn.commit()
        conn.close()
        self.ledger = Ledger(old)
        self.assertEqual(self.ledger.signal_status("A"), "sent")
        self.assertEqual(self.ledger.signal_status("B"), "not_posted")
        self.assertEqual(
            self.ledger.update_status("A", "fill"), "not_posted", "old rows are final, not retried"
        )
        self.assertEqual(self.row("A").state, "open")


class BusyTimeout(LedgerCase):
    """S3: a write-locked file fails fast instead of stalling the worker for 30 s."""

    def test_default_timeout_is_short(self) -> None:
        self.assertLessEqual(ledger_mod.BUSY_TIMEOUT_SECONDS, 1.0)

    def test_locked_file_fails_within_about_a_second(self) -> None:
        other = sqlite3.connect(self.path, isolation_level=None, timeout=0.1)
        other.execute("BEGIN EXCLUSIVE")
        try:
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                self.ledger.record_signal(sig("A"), posted_at=ts(14, 9), dest_msg_id=None)
            self.assertLess(time.monotonic() - started, 3.0)
        finally:
            other.execute("ROLLBACK")
            other.close()


class BackfillRows(LedgerCase):
    """S4: source="backfill" rows stay out of the live views unless asked for."""

    def setUp(self) -> None:
        super().setUp()
        self.ledger.record_signal(sig("LIVE"), posted_at=ts(14, 9), dest_msg_id=1)
        self.ledger.record_signal(sig("BF"), posted_at=ts(14, 10), dest_msg_id=None, source="backfill")
        for ref in ("LIVE", "BF"):
            self.ledger.record_update(Update(ref, "fill", 1.0), at=ts(14, 11), dest_msg_id=None)

    def test_day_week_and_open_trades_leave_backfill_out(self) -> None:
        day = dt.date(2026, 12, 14)
        self.assertEqual([r.signal.ref for r in self.ledger.day(day)], ["LIVE"])
        self.assertEqual([r.signal.ref for r in self.ledger.week(day)], ["LIVE"])
        self.assertEqual([r.signal.ref for r in self.ledger.open_trades()], ["LIVE"])

    def test_include_backfill_shows_them(self) -> None:
        day = dt.date(2026, 12, 14)
        self.assertEqual([r.signal.ref for r in self.ledger.day(day, include_backfill=True)], ["LIVE", "BF"])
        self.assertEqual(len(self.ledger.week(day, include_backfill=True)), 2)
        self.assertEqual(len(self.ledger.open_trades(include_backfill=True)), 2)


if __name__ == "__main__":
    unittest.main()
