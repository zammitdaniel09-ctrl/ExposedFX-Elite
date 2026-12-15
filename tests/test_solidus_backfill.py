"""Tests for scripts/solidus_backfill.py and the samg-replica backfill JSON (no network, no Telegram).

Moved here from samg-replica/telegram/test_solidus_backfill.py (H1). The data lives outside this repo
(samg-replica/telegram/backfill.json and samg-replica/data), so the whole module is skipped where that folder
is absent (CI, other PCs), and also where the chart stack (matplotlib, Pillow) the script imports is missing.
Run: python -m unittest tests.test_solidus_backfill -v
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REPLICA = Path("C:/Users/zammi/Projects/samg-replica")
BACKFILL = REPLICA / "telegram" / "backfill.json"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if not (REPLICA / "data").is_dir() or not BACKFILL.is_file():
    raise unittest.SkipTest(f"samg-replica data not here ({REPLICA / 'data'}): backfill tests skipped")

_spec = importlib.util.spec_from_file_location("solidus_backfill", REPO / "scripts" / "solidus_backfill.py")
bf = importlib.util.module_from_spec(_spec)
sys.modules["solidus_backfill"] = bf
try:
    _spec.loader.exec_module(bf)  # type: ignore[union-attr]
except ImportError as exc:  # matplotlib or Pillow missing (as on the CI runner)
    sys.modules.pop("solidus_backfill", None)
    raise unittest.SkipTest(f"backfill script needs the chart stack: {exc}")

from telegram_worker.solidus import formatter  # noqa: E402
from telegram_worker.solidus.ledger import Ledger  # noqa: E402

FAKE_PNG = b"\x89PNG fake"


def fake_renderer(calls: list):
    def render(sig, bars):
        calls.append((sig, bars))
        return FAKE_PNG

    return render


def utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le")


class DataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.data = bf.load_backfill(BACKFILL)

    def test_ten_final_signals_in_time_order(self) -> None:
        sigs = self.data["signals"]
        self.assertEqual(len(sigs), 10)
        times = [s["signal_time"] for s in sigs]
        self.assertEqual(times, sorted(times))
        for s in sigs:
            kinds = [e["kind"] for e in s["events"]]
            self.assertTrue({"cancel", "sl", "stop_silent", "tp3"} & set(kinds), s["ref"])
            self.assertEqual(s["entry_source"], "1m")
            self.assertEqual(s["profile"], "Dec 2026")

    def test_tradingview_entry_and_sl_identical(self) -> None:
        for s in self.data["signals"]:
            tv = s["tradingview"]
            self.assertIsNotNone(tv, s["ref"])
            self.assertAlmostEqual(tv["entry"], s["entry"], delta=0.0005)
            self.assertAlmostEqual(tv["sl"], s["sl"], delta=0.0005)

    def test_alert_text_parses_to_the_same_signal(self) -> None:
        for s in self.data["signals"]:
            self.assertEqual(formatter.parse_alert(s["alert_text"]), bf.signal_of(s), s["ref"])
            for e in s["events"]:
                if e["message"]:
                    self.assertEqual(formatter.parse_alert(e["alert_text"]), bf.update_of(s["ref"], e))
                else:
                    self.assertEqual(e["kind"], "stop_silent")
                    self.assertIsNone(e["alert_text"])

    def test_results_follow_the_ledger_convention(self) -> None:
        rows = [bf.trade_row(s) for s in self.data["signals"]]
        for s, row in zip(self.data["signals"], rows):
            self.assertEqual(row.result_pips, s["result_pips"], s["ref"])
            self.assertEqual(row.result_r, s["result_r"], s["ref"])
            self.assertEqual(bf.outcome_text(row), s["outcome"], s["ref"])
        tot = bf.totals(rows)
        for key, value in tot.items():
            self.assertEqual(value, self.data["totals"][key], key)


class HelperTests(unittest.TestCase):
    def test_bars_at_keeps_only_closed_candles(self) -> None:
        candles = {"3": [[0, 1, 1, 1, 1], [180, 1, 1, 1, 1], [360, 1, 1, 1, 1]], "15": [[0, 1, 1, 1, 1]]}
        out = bf.bars_at(candles, 360)
        self.assertEqual([r[0] for r in out["3"]], [0, 180])
        self.assertNotIn("15", out)  # the 15m bar closes at 900
        self.assertEqual(
            len(bf.bars_at({"1": [[i * 60, 1, 1, 1, 1] for i in range(500)]}, 1e9, 300)["1"]), 300
        )

    def test_number_texts(self) -> None:
        self.assertEqual(bf.pips_text(-38.0), "-38")
        self.assertEqual(bf.pips_text(208.4), "+208.4")
        self.assertEqual(bf.pips_text(None), "-")
        self.assertEqual(bf.r_text(3.0), "+3.0R")
        self.assertEqual(bf.r_text(-1.0), "-1.0R")
        self.assertEqual(bf.r_text(0.75), "+0.75R")
        self.assertEqual(bf.r_text(4.6), "+4.6R")


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.data = bf.load_backfill(BACKFILL)
        cls.calls: list = []
        candles = {"3": [[t, 1.0, 2.0, 0.5, 1.5] for t in range(1797199920, 1797290000, 180)]}
        cls.plan = bf.build_plan(cls.data, candles, renderer=fake_renderer(cls.calls))

    def test_order_and_threading(self) -> None:
        plan = self.plan
        self.assertEqual(plan[0].kind, "opening")
        self.assertIn(bf.OPENING_NOTE, plan[0].post.text)
        self.assertEqual(plan[-1].kind, "summary")
        signals = [i for i, p in enumerate(plan) if p.kind == "signal"]
        self.assertEqual([plan[i].ref for i in signals], [s["ref"] for s in self.data["signals"]])
        for i, p in enumerate(plan):
            if p.kind == "update":
                self.assertEqual(plan[p.reply_to].kind, "signal")
                self.assertEqual(plan[p.reply_to].ref, p.ref)
                self.assertLess(p.reply_to, i)
            else:
                self.assertIsNone(p.reply_to)
        sent = sum(1 for s in self.data["signals"] for e in s["events"] if e["message"])
        self.assertEqual(sum(p.kind == "update" for p in plan), sent)
        self.assertEqual(len(plan), 1 + 10 + sent + 1)

    def test_chart_gets_only_candles_closed_at_signal_time(self) -> None:
        self.assertEqual(len(self.calls), 10)
        for (sig, bars), s in zip(self.calls, self.data["signals"]):
            self.assertEqual(sig.ref, s["ref"])
            self.assertLessEqual(bars["3"][-1][0] + 180, s["signal_time"])
            self.assertEqual(bars["3"][-1][0], s["ref_bar_open"])  # the signal bar itself is the last candle

    def test_signal_and_update_captions(self) -> None:
        for p in self.plan:
            if p.kind in ("signal", "update"):
                self.assertNotIn("Engine history", p.post.text)
                self.assertEqual(type(p.post.entities[0]).__name__, "MessageEntityCustomEmoji")
            if p.kind == "signal":
                self.assertEqual(p.post.image_png, FAKE_PNG)
                self.assertTrue(p.post.text.endswith("NOT FINANCIAL ADVICE\n⭐ t.me/SolidusEngine"))
            n = bf.utf16_len(p.post.text)
            for e in p.post.entities:
                self.assertGreaterEqual(e.offset, 0)
                self.assertLessEqual(e.offset + e.length, n)
            self.assertLessEqual(n, 1024)

    def test_summary_is_labelled_theoretical(self) -> None:
        text = self.plan[-1].post.text
        self.assertIn("Theoretical", text)
        self.assertIn("not live trades", text)
        self.assertIn("Net: +4.6R (+274.7 pips)", text)
        self.assertTrue(text.endswith("NOT FINANCIAL ADVICE\n⭐ t.me/SolidusEngine"))
        self.assertNotIn("—", text)
        self.assertNotIn("—", bf.OPENING_NOTE)

    def test_plan_json(self) -> None:
        out = bf.plan_json(self.plan)
        self.assertEqual([o["index"] for o in out], list(range(len(out))))
        json.dumps(out)
        first_signal = next(o for o in out if o["kind"] == "signal")
        self.assertIsNotNone(first_signal["image_png_b64"])
        ent = first_signal["entities"][0]
        self.assertEqual(set(ent), {"type", "offset", "length", "extra"})
        self.assertEqual(ent["type"], "MessageEntityCustomEmoji")
        self.assertIsNone(out[0]["image_png_b64"])

    def test_preview_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bf.write_preview(self.plan, Path(tmp))
            names = {p.name for p in Path(tmp).iterdir()}
            self.assertIn("index.md", names)
            self.assertIn("000.txt", names)
            self.assertIn("001.png", names)
            self.assertEqual(sum(n.endswith(".txt") for n in names), len(self.plan))


class LedgerTests(unittest.TestCase):
    def test_record_ledger_is_idempotent_and_final(self) -> None:
        data = bf.load_backfill(BACKFILL)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "l.sqlite3")
            try:
                events = sum(len(s["events"]) for s in data["signals"])
                self.assertEqual(bf.record_ledger(data, ledger), (10, events))
                self.assertEqual(bf.record_ledger(data, ledger), (0, 0))
                sources = {r[0] for r in ledger.db.execute("SELECT source FROM signals")}
                self.assertEqual(sources, {"backfill"})
                self.assertEqual(ledger.open_trades(include_backfill=True), [])
                day = dt.datetime.fromtimestamp(data["signals"][0]["signal_time"], dt.timezone.utc).date()
                monday = day - dt.timedelta(days=day.weekday())
                # S4: the live views never count backfill rows
                self.assertEqual((ledger.day(day), ledger.week(monday), ledger.open_trades()), ([], [], []))
                rows = {r.signal.ref: r for r in ledger.day(day, include_backfill=True)}
                for s in data["signals"]:
                    self.assertEqual(rows[s["ref"]].result_r, s["result_r"])
                    self.assertEqual(rows[s["ref"]].result_pips, s["result_pips"])
            finally:
                ledger.close()


class LiveLedgerGuardTests(unittest.TestCase):
    """S4: --ledger refuses a file with the live ledger's name unless --allow-live-ledger is given."""

    def test_live_ledger_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "solidus_ledger.sqlite3"
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err:
                bf.main(["--ledger", str(target)])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--allow-live-ledger", err.getvalue())
            self.assertFalse(target.exists(), "nothing was written")
            upper = Path(tmp) / "SOLIDUS_LEDGER.SQLITE3"
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bf.main(["--ledger", str(upper)])

    def test_allow_live_ledger_and_other_names_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "solidus_ledger.sqlite3"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(bf.main(["--ledger", str(target), "--allow-live-ledger"]), 0)
                self.assertEqual(bf.main(["--ledger", str(Path(tmp) / "scratch.sqlite3")]), 0)
            self.assertTrue(target.exists())


if __name__ == "__main__":
    unittest.main()
