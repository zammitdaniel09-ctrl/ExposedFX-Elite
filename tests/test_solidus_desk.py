"""Solidus desk notices: session opens and the week recap, built only from ledger facts."""

import datetime as dt
import re
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker.solidus import desk  # noqa: E402
from telegram_worker.solidus.types import Post  # noqa: E402
from telethon.tl.types import MessageEntityBold, MessageEntityItalic  # noqa: E402

BANNED = re.compile(
    r"\b(we|our|us|i|team|staff|analysts?|traders?|members?|mentors?|our desk|subscribers?|win rate)\b",
    re.IGNORECASE,
)


def sig(side, entry):
    return SimpleNamespace(side=side, entry=entry, symbol="XAUUSD", ref=f"{int(entry * 1000)}{side[0]}")


def row(side, entry, state, *, filled=True, tp_hit=0, stopped=False, pips=None, r=None):
    return SimpleNamespace(
        signal=sig(side, entry),
        posted_at=1.0,
        filled_at=2.0 if filled else None,
        cancelled_at=3.0 if state == "cancelled" else None,
        tp_hit=tp_hit,
        stopped=stopped,
        result_pips=pips,
        result_r=r,
        state=state,
    )


class FakeLedger:
    def __init__(self, day_rows=(), open_rows=(), week_rows=()):
        self.day_rows, self.open_rows, self.week_rows = (list(day_rows), list(open_rows), list(week_rows))
        self.calls = []

    def day(self, date_utc):
        self.calls.append(("day", date_utc))
        return list(self.day_rows)

    def week(self, monday_utc):
        self.calls.append(("week", monday_utc))
        return list(self.week_rows)

    def open_trades(self):
        self.calls.append(("open_trades",))
        return list(self.open_rows)


def spans(text, entities, kind):
    raw = text.encode("utf-16-le")
    return [
        raw[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le")
        for e in entities
        if isinstance(e, kind)
    ]


def numbers(text):
    return [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)]


def assert_numbers_from(test, text, allowed):
    allowed = [float(a) for a in allowed]
    for value in numbers(text):
        test.assertTrue(
            any(abs(value - a) < 1e-6 for a in allowed), f"number {value} not from the ledger in:\n{text}"
        )


class SessionOpenTests(unittest.TestCase):
    now = dt.datetime(2026, 12, 15, 8, 0, tzinfo=dt.timezone.utc)  # Tuesday

    def ledger(self):
        open_trade = row("SELL", 3664.55, "open")
        pending = row("BUY", 3650.1, "pending", filled=False)
        done = row("SELL", 3671.2, "tp1", tp_hit=1, pips=29.1, r=0.75)
        return FakeLedger(day_rows=[open_trade, pending, done], open_rows=[open_trade])

    def test_london_notice_layout_and_facts(self):
        ledger = self.ledger()
        post = desk.build_session_open(self.now, ledger, "london")
        self.assertIsInstance(post, Post)
        lines = post.text.split("\n")
        self.assertEqual(lines[0], "⏰ LONDON SESSION OPEN")
        self.assertIn("Signals today: 3", post.text)
        self.assertIn("Open trades: 1", post.text)
        self.assertIn("SELL from 3664.550", post.text)
        self.assertIn("Pending orders: 1", post.text)
        self.assertIn("BUY LIMIT at 3650.100", post.text)
        self.assertIn(lines[-4], desk.CLOSING_LINES)
        self.assertEqual(lines[-2:], ["⚠️ NOT FINANCIAL ADVICE", "⭐ t.me/SolidusEngine"])
        bold = spans(post.text, post.entities, MessageEntityBold)
        self.assertEqual(bold[0], "LONDON SESSION OPEN")
        self.assertEqual(bold[-2:], ["NOT FINANCIAL ADVICE", "t.me/SolidusEngine"])
        self.assertIn(("day", dt.date(2026, 12, 15)), ledger.calls)
        self.assertEqual(post.name, "session_london")
        self.assertNotIn("**", post.text)

    def test_numbers_only_from_ledger(self):
        post = desk.build_session_open(self.now, self.ledger(), "london")
        # counts 3, 1, 1; entries of the open and pending trades; "3m" is the fixed timeframe
        assert_numbers_from(self, post.text, [3, 1, 3664.55, 3650.1])

    def test_new_york_label(self):
        post = desk.build_session_open(self.now.replace(hour=14, minute=30), self.ledger(), "new_york")
        self.assertTrue(post.text.startswith("⏰ NEW YORK SESSION OPEN\n"))
        self.assertEqual(post.name, "session_new_york")

    def test_quiet_day_says_so_without_invented_numbers(self):
        post = desk.build_session_open(self.now, FakeLedger(), "london")
        self.assertIn("No signals yet today.", post.text)
        self.assertNotIn("Open trades", post.text)
        assert_numbers_from(self, post.text, [3])

    def test_no_pending_line_without_pending(self):
        ledger = FakeLedger(day_rows=[row("SELL", 3671.2, "tp1", tp_hit=1, pips=29.1, r=0.75)])
        post = desk.build_session_open(self.now, ledger, "london")
        self.assertIn("Signals today: 1", post.text)
        self.assertIn("Open trades: 0", post.text)
        self.assertNotIn("Pending", post.text)

    def test_closing_line_changes_by_date(self):
        seen = set()
        for offset in range(len(desk.CLOSING_LINES)):
            now = self.now + dt.timedelta(days=offset)
            text = desk.build_session_open(now, FakeLedger(), "london").text
            line = text.split("\n")[-4]
            self.assertIn(line, desk.CLOSING_LINES)
            seen.add(line)
        self.assertEqual(len(seen), len(desk.CLOSING_LINES))

    def test_unknown_session_or_no_ledger(self):
        self.assertIsNone(desk.build_session_open(self.now, FakeLedger(), "tokyo"))
        self.assertIsNone(desk.build_session_open(self.now, None, "london"))

    def test_no_invented_people(self):
        for session in ("london", "new_york"):
            text = desk.build_session_open(self.now, self.ledger(), session).text
            self.assertIsNone(BANNED.search(text), text)
        for line in desk.CLOSING_LINES:
            self.assertIsNone(BANNED.search(line), line)
            self.assertNotIn("—", line)


class WeekRecapTests(unittest.TestCase):
    now = dt.datetime(2026, 12, 18, 22, 15, tzinfo=dt.timezone.utc)  # Friday

    def ledger(self):
        return FakeLedger(
            week_rows=[
                row("SELL", 3664.55, "tp3", tp_hit=3, pips=116.4, r=3.0),
                row("BUY", 3650.1, "stopped", stopped=True, pips=-38.8, r=-1.0),
                row("SELL", 3671.2, "tp1", tp_hit=1, stopped=True, pips=29.1, r=0.75),
                row("BUY", 3640.0, "cancelled", filled=False),
                row("SELL", 3680.25, "open"),
                row("BUY", 3633.3, "pending", filled=False),
            ]
        )

    def test_recap_counts_and_results(self):
        ledger = self.ledger()
        post = desk.build_week_recap(self.now, ledger)
        self.assertIn(("week", dt.date(2026, 12, 14)), ledger.calls)
        lines = post.text.split("\n")
        self.assertEqual(lines[0], "\U0001f5d3 WEEK RECAP · XAUUSD 3m")
        self.assertEqual(lines[1], "Engine results, all signals counted")
        self.assertEqual(lines[2], "14 to 18 Dec 2026")
        for expected in (
            "Signals: 6",
            "Filled: 4",
            "Reached TP1 or better: 2",
            "Stopped: 1",
            "Still open: 1",
            "Cancelled: 1",
            "Net pips: +106.7",
            "Net R: +2.75R",
            "Best trade: SELL from 3664.550, +116.4 pips (+3.00R)",
            "Worst trade: BUY from 3650.100, -38.8 pips (-1.00R)",
        ):
            self.assertIn(expected, lines)
        self.assertEqual(lines[-2:], ["⚠️ NOT FINANCIAL ADVICE", "⭐ t.me/SolidusEngine"])
        self.assertEqual(
            spans(post.text, post.entities, MessageEntityItalic), ["Engine results, all signals counted"]
        )
        self.assertIn("WEEK RECAP · XAUUSD 3m", spans(post.text, post.entities, MessageEntityBold))
        self.assertEqual(post.name, "week_recap")

    def test_numbers_only_from_ledger(self):
        post = desk.build_week_recap(self.now, self.ledger())
        allowed = [6, 4, 2, 1, 106.7, 2.75, 116.4, 3.0, 38.8, 3664.55, 3650.1]
        allowed += [3, 14, 18, 2026]  # "3m" timeframe and the week's dates
        assert_numbers_from(self, post.text, allowed)

    def test_tp1_then_stop_counts_as_tp1(self):
        ledger = FakeLedger(week_rows=[row("SELL", 3671.2, "tp1", tp_hit=1, stopped=True, pips=29.1, r=0.75)])
        text = desk.build_week_recap(self.now, ledger).text
        self.assertIn("Reached TP1 or better: 1", text)
        self.assertIn("Stopped: 0", text)
        self.assertNotIn("Worst trade", text)  # one result: only the best line

    def test_empty_week(self):
        post = desk.build_week_recap(self.now, FakeLedger())
        self.assertIn("The engine printed no signals this week.", post.text)
        self.assertIn("Engine results, all signals counted", post.text)
        assert_numbers_from(self, post.text, [3, 14, 18, 2026])

    def test_week_across_months(self):
        now = dt.datetime(2026, 12, 4, 22, 15, tzinfo=dt.timezone.utc)
        ledger = FakeLedger()
        text = desk.build_week_recap(now, ledger).text
        self.assertIn("30 Nov to 4 Dec 2026", text)
        self.assertIn(("week", dt.date(2026, 11, 30)), ledger.calls)

    def test_no_ledger(self):
        self.assertIsNone(desk.build_week_recap(self.now, None))

    def test_runners_after_tp1_or_tp2_count_as_still_open(self):
        ledger = FakeLedger(
            week_rows=[
                row("SELL", 3664.55, "tp1", tp_hit=1, pips=29.1, r=0.75),
                row("BUY", 3650.1, "tp2", tp_hit=2, pips=58.2, r=1.5),
                row("SELL", 3671.2, "tp1", tp_hit=1, stopped=True, pips=29.1, r=0.75),
                row("BUY", 3640.0, "open"),
            ]
        )
        self.assertIn("Still open: 3", desk.build_week_recap(self.now, ledger).text.split("\n"))

    def test_best_and_worst_are_by_pips(self):
        ledger = FakeLedger(
            week_rows=[
                row("SELL", 3664.55, "stopped", stopped=True, pips=-25.4, r=-1.0),
                row("BUY", 3650.1, "stopped", stopped=True, pips=-271.3, r=-1.0),
                row("SELL", 3671.2, "tp1", tp_hit=1, stopped=True, pips=96.6, r=0.75),
                row("BUY", 3640.0, "tp3", tp_hit=3, pips=42.0, r=3.0),
            ]
        )
        lines = desk.build_week_recap(self.now, ledger).text.split("\n")
        self.assertIn("Best trade: SELL from 3671.200, +96.6 pips (+0.75R)", lines)
        self.assertIn("Worst trade: BUY from 3650.100, -271.3 pips (-1.00R)", lines)

    def test_no_loss_means_no_worst_line(self):
        ledger = FakeLedger(week_rows=[row("SELL", 3664.55, "tp3", tp_hit=3, pips=116.4, r=3.0)] * 2)
        text = desk.build_week_recap(self.now, ledger).text
        self.assertIn("Best trade", text)
        self.assertNotIn("Worst trade", text)

    def test_no_invented_people(self):
        text = desk.build_week_recap(self.now, self.ledger()).text
        self.assertIsNone(BANNED.search(text), text)
        self.assertNotIn("—", text)


if __name__ == "__main__":
    unittest.main()
