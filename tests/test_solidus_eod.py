"""Solidus end-of-day post: day choice, the End of day / Today so far title (review S8), totals, caption, empty
day, the v2 picture (net R focal, filled trades only, at most 8 rows and "+N more") and the PNG.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
# Load the package without running a production worker (same pattern as the other worker tests).
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]

from telethon.tl.types import MessageEntityBold, MessageEntityCode, MessageEntityItalic  # noqa: E402

from telegram_worker.solidus import emoji, eod  # noqa: E402
from telegram_worker.solidus.ledger import TradeRow, build_row  # noqa: E402
from telegram_worker.solidus.types import Signal  # noqa: E402

from telegram_worker.solidus import cards  # noqa: E402  (imports without Pillow; drawing needs it)

HAVE_FONT = importlib.util.find_spec("PIL") is not None and bool(cards.REGULAR)  # no Pillow on CI

UTC = dt.timezone.utc
DAY = dt.date(2026, 12, 11)


def ts(hour: int, minute: int = 0, day: int = 11) -> float:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp()


def sig(ref: str, sl_pips: float = 40.0, rr3: float = 3.0, side: str = "BUY") -> Signal:
    return Signal(
        ref, side, "XAUUSD", "3", 3700.0, 3696.0, 3703.0, 3706.0, 3712.0, sl_pips,
        (round(sl_pips * 0.75, 1), round(sl_pips * 1.5, 1), round(sl_pips * rr3, 1)), (0.75, 1.5, rr3),
    )  # fmt: skip


def row(ref: str, hour: int, *kinds: str, sl_pips: float = 40.0, rr3: float = 3.0) -> TradeRow:
    updates = {k: (1.0, None, ts(hour, 1 + i)) for i, k in enumerate(kinds)}
    return build_row(sig(ref, sl_pips, rr3), ts(hour), updates)


def built_day() -> list[TradeRow]:
    return [
        row("PEND", 1),
        row("OPEN", 2, "fill"),
        row("TP1", 3, "fill", "tp1"),
        row("TP2", 4, "fill", "tp1", "tp2"),
        row("TP3", 5, "fill", "tp1", "tp2", "tp3", rr3=3.2),
        row("SL", 6, "fill", "sl", sl_pips=50.0),
        row("SL1", 7, "fill", "tp1", "sl"),
        row("CXL", 8, "cancel"),
    ]


class FakeLedger:
    def __init__(self, rows: list[TradeRow]) -> None:
        self.rows = rows
        self.asked: list[dt.date] = []

    def day(self, date_utc: dt.date) -> list[TradeRow]:
        self.asked.append(date_utc)
        return list(self.rows)


class BrokenLedger:
    def day(self, date_utc: dt.date) -> list[TradeRow]:
        raise RuntimeError("disk gone")


def spans(text: str, entities: list, kind: type) -> list[str]:
    raw = text.encode("utf-16-le")
    return [
        raw[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le")
        for e in entities
        if isinstance(e, kind)
    ]


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


class DayChoice(unittest.TestCase):
    def test_just_after_midnight_reports_yesterday(self) -> None:
        self.assertEqual(eod.report_day(dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC)), (DAY, True))

    def test_daytime_reports_today_so_far(self) -> None:
        self.assertEqual(eod.report_day(dt.datetime(2026, 12, 11, 21, 0, tzinfo=UTC)), (DAY, False))

    def test_naive_and_other_zones_are_read_as_utc(self) -> None:
        malta = dt.timezone(dt.timedelta(hours=1))
        self.assertEqual(eod.report_day(dt.datetime(2026, 12, 12, 1, 30, tzinfo=malta)), (DAY, True))
        self.assertEqual(eod.report_day(dt.datetime(2026, 12, 12, 0, 30)), (DAY, True))

    def test_build_asks_the_ledger_for_that_day(self) -> None:
        ledger = FakeLedger([])
        with mock.patch.object(eod, "render_png", return_value=b"png"):
            post = run(eod.build_eod(dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC), ledger))
        self.assertEqual(ledger.asked, [DAY])
        self.assertEqual(post.name, "eod-2026-12-11")

    def test_explicit_day(self) -> None:
        ledger = FakeLedger([])
        with mock.patch.object(eod, "render_png", return_value=b"png"):
            post = run(eod.build_eod(dt.datetime(2026, 12, 14, 12, tzinfo=UTC), ledger, day=DAY))
        self.assertIn("End of day", post.text)


class Title(unittest.TestCase):
    """Review S8: 'End of day' for a day already over and for the 22:05 UTC run; 'Today so far' only while
    more than 3 hours of the UTC day are left."""

    def test_is_final(self) -> None:
        at = lambda h, m=0, d=11: dt.datetime(2026, 12, d, h, m, tzinfo=UTC)  # noqa: E731
        self.assertFalse(eod.is_final(DAY, at(9, 30)))
        self.assertFalse(eod.is_final(DAY, at(20, 59)))
        self.assertTrue(eod.is_final(DAY, at(21, 0)))  # exactly 3 hours left
        self.assertTrue(eod.is_final(DAY, at(22, 5)))
        self.assertTrue(eod.is_final(DAY, at(0, 5, d=12)))
        self.assertFalse(eod.is_final(dt.date(2026, 12, 12), at(23, 0)))  # a day not started yet
        self.assertTrue(eod.is_final(DAY, dt.datetime(2026, 12, 11, 22, 5)))  # naive is UTC

    def test_scheduled_2205_run_is_end_of_day_and_still_lists_open_trades(self) -> None:
        captured: dict = {}

        def fake_png(rows, day, complete, **kw):  # type: ignore[no-untyped-def]
            captured.update(kw, complete=complete)
            return b"png"

        with mock.patch.object(eod, "render_png", fake_png):
            post = run(eod.build_eod(dt.datetime(2026, 12, 11, 22, 5, tzinfo=UTC), FakeLedger(built_day())))
        self.assertTrue(post.text.startswith("\U0001f4c8 SOLIDUS · End of day\nFri 11 Dec 2026"))
        self.assertNotIn("so far", post.text)
        self.assertIn("Still open = 3", post.text)  # the day is not over: running trades are still shown
        self.assertIn("Pending = 1", post.text)
        self.assertEqual((captured["final"], captured["complete"]), (True, False))

    def test_daytime_run_is_today_so_far(self) -> None:
        with mock.patch.object(eod, "render_png", return_value=b"png"):
            post = run(eod.build_eod(dt.datetime(2026, 12, 11, 20, 59, tzinfo=UTC), FakeLedger(built_day())))
        self.assertIn("SOLIDUS · Today so far", post.text)

    def test_caption_final_defaults_to_complete(self) -> None:
        self.assertIn("End of day", eod.build_caption([], DAY, True)[0])
        self.assertIn("Today so far", eod.build_caption([], DAY, False)[0])
        self.assertIn("End of day", eod.build_caption([], DAY, False, final=True)[0])
        self.assertEqual(eod.title_text(True), "End of day")
        self.assertEqual(eod.title_text(False), "Today so far")


class Totals(unittest.TestCase):
    def test_totals_for_a_built_day(self) -> None:
        t = eod.totals(built_day())
        self.assertEqual((t.signals, t.filled, t.cancelled, t.tp1_plus, t.stopped), (8, 6, 1, 4, 1))
        self.assertEqual((t.open, t.pending), (3, 1))  # OPEN, TP1 and TP2 still running
        # TP1 30 + TP2 60 + TP3 128 - SL 50 + SL-after-TP1 30 = 198 pips; 0.75 + 1.5 + 3.2 - 1 + 0.75 = 5.2R
        self.assertEqual(t.net_pips, 198.0)
        self.assertEqual(t.net_r, 5.2)

    def test_row_outcomes(self) -> None:
        got = {r.signal.ref: eod.outcome(r) for r in built_day()}
        self.assertEqual(
            got,
            {
                "PEND": "Pending",
                "OPEN": "Open",
                "TP1": "TP1 reached",
                "TP2": "TP2 reached",
                "TP3": "TP3 reached",
                "SL": "Stopped",
                "SL1": "TP1 reached",
                "CXL": "Cancelled",
            },
        )

    def test_number_formats(self) -> None:
        self.assertEqual(eod.fmt_r(0.75), "+0.75R")
        self.assertEqual(eod.fmt_r(-1.0), "-1R")
        self.assertEqual(eod.fmt_r(3.0), "+3R")
        self.assertEqual(eod.fmt_r(0.0), "0R")
        self.assertEqual(eod.fmt_r(None), "-")
        self.assertEqual(eod.fmt_pips(29.1), "+29.1")
        self.assertEqual(eod.fmt_pips(-38.8), "-38.8")
        self.assertEqual(eod.fmt_pips(0.0), "0.0")
        self.assertEqual(eod.fmt_price(3664.55), "3,664.550")
        self.assertEqual(eod.day_label(dt.date(2026, 12, 14)), "Mon 14 Dec 2026")


class Caption(unittest.TestCase):
    def build(self, rows: list[TradeRow], now: dt.datetime) -> tuple[str, list]:
        with mock.patch.object(eod, "render_png", return_value=b"png"):
            post = run(eod.build_eod(now, FakeLedger(rows)))
        self.assertIsNotNone(post)
        return post.text, post.entities

    def test_full_day_caption(self) -> None:
        text, entities = self.build(built_day(), dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC))
        self.assertTrue(text.startswith("\U0001f4c8 SOLIDUS · End of day\nFri 11 Dec 2026 · XAUUSD\n\n"))
        for line in ("Signals = 8", "Filled = 6", "Cancelled = 1", "TP1 or better = 4", "Stopped = 1"):
            self.assertIn(line, text)
        self.assertIn("Net = +198.0 pips · +5.2R", text)
        self.assertTrue(text.endswith("Engine results. Not financial advice.\n⭐ t.me/SolidusEngine"))
        self.assertNotIn("Still open", text)
        bold = spans(text, entities, MessageEntityBold)
        self.assertEqual(
            bold,
            [
                "SOLIDUS · End of day",
                "Signals",
                "Filled",
                "Cancelled",
                "TP1 or better",
                "Stopped",
                "Net",
                "t.me/SolidusEngine",
            ],
        )
        self.assertEqual(
            spans(text, entities, MessageEntityCode), ["8", "6", "1", "4", "1", "+198.0 pips", "+5.2R"]
        )
        self.assertEqual(
            spans(text, entities, MessageEntityItalic), ["Engine results. Not financial advice."]
        )
        self.assertNotIn("—", text)

    def test_so_far_caption_lists_open_and_pending(self) -> None:
        text, _ = self.build(built_day(), dt.datetime(2026, 12, 11, 15, 0, tzinfo=UTC))
        self.assertIn("SOLIDUS · Today so far", text)
        self.assertIn("Still open = 3", text)
        self.assertIn("Pending = 1", text)

    def test_empty_day(self) -> None:
        text, entities = self.build([], dt.datetime(2026, 12, 14, 0, 5, tzinfo=UTC))
        self.assertIn("Sun 13 Dec 2026", text)
        self.assertIn("No signals from the engine that day.", text)
        self.assertNotIn("Net", text)
        self.assertTrue(text.endswith("Engine results. Not financial advice.\n⭐ t.me/SolidusEngine"))

    def test_animated_emoji_and_brand_line(self) -> None:
        text, entities = eod.build_caption([], DAY, True, registry=object())
        ids = [e.document_id for e in entities if hasattr(e, "document_id")]
        self.assertEqual(ids, [emoji.SLOTS["RESULTS"][1], emoji.SLOTS["BRAND"][1]])
        self.assertTrue(text.endswith("\n⭐ t.me/SolidusEngine"))


class Failures(unittest.TestCase):
    def test_ledger_error_returns_none(self) -> None:
        with self.assertLogs("solidus.eod", "WARNING") as logs:
            post = run(eod.build_eod(dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC), BrokenLedger()))
        self.assertIsNone(post)
        self.assertIn("[SOLIDUS EOD FAILED]", logs.output[0])

    def test_image_error_still_returns_caption(self) -> None:
        with mock.patch.object(eod, "render_png", side_effect=OSError("no font")):
            with self.assertLogs("solidus.eod", "WARNING"):
                post = run(
                    eod.build_eod(dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC), FakeLedger(built_day()))
                )
        self.assertIsNone(post.image_png)
        self.assertIn("Signals = 8", post.text)


def png_size(png: bytes) -> tuple[int, int]:
    from io import BytesIO

    from PIL import Image as PILImage

    with PILImage.open(BytesIO(png)) as image:
        return image.size


class Recorder:
    """Records every text drawn through cards.draw_text, cards.draw_runs and cards.draw_caps."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.runs: list[str] = []
        self.caps: list[str] = []

    def __enter__(self) -> "Recorder":
        real_text, real_runs, real_caps = (cards.draw_text, cards.draw_runs, cards.draw_caps)

        def text(img, xy, value, **kw):  # type: ignore[no-untyped-def]
            self.texts.append(str(value))
            return real_text(img, xy, value, **kw)

        def runs(img, xy, pieces, **kw):  # type: ignore[no-untyped-def]
            self.runs.append("".join(p[0] for p in pieces))
            return real_runs(img, xy, pieces, **kw)

        def caps(img, xy, value, **kw):  # type: ignore[no-untyped-def]
            self.caps.append(str(value))
            return real_caps(img, xy, value, **kw)

        self.patches = [
            mock.patch.object(cards, "draw_text", text),
            mock.patch.object(cards, "draw_runs", runs),
            mock.patch.object(cards, "draw_caps", caps),
        ]
        for patcher in self.patches:
            patcher.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for patcher in self.patches:
            patcher.stop()


@unittest.skipUnless(HAVE_FONT, "Pillow or matplotlib's DejaVu fonts are missing")
class Picture(unittest.TestCase):
    def test_png_for_a_day(self) -> None:
        post = run(eod.build_eod(dt.datetime(2026, 12, 12, 0, 5, tzinfo=UTC), FakeLedger(built_day())))
        self.assertTrue(post.image_png.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = png_size(post.image_png)
        self.assertEqual(width, 2000)
        self.assertLessEqual(height, 1250)
        self.assertGreaterEqual(height, 700)

    def test_net_r_is_the_focal_point_with_counts_and_filled_trades_only(self) -> None:
        with Recorder() as seen:
            eod.render_png(built_day(), DAY, True)
        self.assertIn("+5.2R", seen.texts)  # the net R, large
        self.assertIn("+198.0 pips", seen.runs)
        self.assertIn(
            "8 signals   ·   6 filled   ·   4 TP1 or better   ·   1 stopped   ·   1 cancelled", seen.runs
        )
        self.assertEqual(seen.caps, ["End of day"])
        # filled trades only (02:00 .. 07:00); the pending 01:00 and the cancelled 08:00 are not listed
        times = [t for t in seen.texts if len(t) == 5 and t[2] == ":"]
        self.assertEqual(times, ["02:00", "03:00", "04:00", "05:00", "06:00", "07:00"])
        self.assertNotIn("Cancelled", seen.texts)
        self.assertNotIn("Pending", seen.texts)
        self.assertIn("TP1 reached, then stop", seen.texts)
        self.assertIn("3,700.000", seen.texts)
        self.assertFalse(any("more" in t for t in seen.texts))
        # no table header row, no boxed tiles: the old strip labels are gone
        for gone in ("TIME UTC", "NET PIPS", "NET R", "OUTCOME"):
            self.assertNotIn(gone, [t.upper() for t in seen.texts if t.isupper()])

    def test_today_so_far_label_carries_the_time(self) -> None:
        now = dt.datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
        with Recorder() as seen:
            eod.render_png(built_day(), DAY, False, now_utc=now, final=False)
        self.assertEqual(seen.caps, ["Today so far  ·  to 09:30 UTC"])
        with Recorder() as seen:
            eod.render_png(built_day(), DAY, False, now_utc=now, final=True)
        self.assertEqual(seen.caps, ["End of day"])

    def test_png_for_an_empty_day(self) -> None:
        with Recorder() as seen:
            png = eod.render_png([], dt.date(2026, 12, 13), True)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(png_size(png), (2000, eod.EMPTY_HEIGHT))
        self.assertIn("No signals from the engine that day.", seen.texts)
        self.assertEqual(len([t for t in seen.texts if t.startswith("No signals")]), 1)

    def test_more_than_8_filled_shows_8_and_a_more_line(self) -> None:
        rows = [row(f"R{i:02d}", i, "fill", "sl") for i in range(17)] + [row("CXL", 18, "cancel")]
        with Recorder() as seen:
            png = eod.render_png(rows, DAY, True)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertLessEqual(png_size(png)[1], 1250)
        times = [t for t in seen.texts if len(t) == 5 and t[2] == ":"]
        self.assertEqual(times, [f"{h:02d}:00" for h in range(8)])  # the first 8 filled, in time order
        self.assertIn("+9 more", seen.texts)
        self.assertIn("-17R", seen.texts)  # the net R counts every trade
        self.assertIn(
            "18 signals   ·   17 filled   ·   0 TP1 or better   ·   17 stopped   ·   1 cancelled", seen.runs
        )

    def test_signals_but_none_filled(self) -> None:
        with Recorder() as seen:
            eod.render_png([row("CXL", 8, "cancel"), row("PEND", 9)], DAY, True)
        self.assertIn("0R", seen.texts)
        self.assertIn("No signal filled.", seen.texts)


if __name__ == "__main__":
    unittest.main()
