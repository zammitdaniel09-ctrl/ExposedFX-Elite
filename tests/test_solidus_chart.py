"""Solidus chart and cards: PNG shape, buy and sell, label de-collision, None fallbacks, card helpers, the v2
quiet design (calm candles, top line), no process-wide matplotlib changes (review S6) and
imports without Pillow (review S1).

No network: candles are synthetic and tv_candles.fetch_bars is replaced by a fake. Chart tests skip when
matplotlib or Pillow is missing (CI), as tests/test_vip_chart_photo.py does; the cards tests need only Pillow;
the import test needs neither."""

import asyncio
import importlib.util
import io
import math
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
if not hasattr(package, "__path__"):
    package.__path__ = [str(ROOT / "telegram_worker")]

try:
    from PIL import Image

    HAVE_PIL = True
except ImportError:  # CI installs no Pillow (review S1)
    Image = None
    HAVE_PIL = False

from telegram_worker.solidus import cards, chart, theme  # noqa: E402  (both import without Pillow)
from telegram_worker.solidus.types import Signal  # noqa: E402

HAVE_MPL = HAVE_PIL and importlib.util.find_spec("matplotlib") is not None

PNG = b"\x89PNG\r\n\x1a\n"


def sell() -> Signal:
    return Signal(
        ref="1797283260000S",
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


def buy() -> Signal:
    return Signal(
        ref="1797273900000B",
        side="BUY",
        symbol="XAUUSD",
        timeframe="3",
        entry=3669.65,
        sl=3666.295,
        tp1=3672.166,
        tp2=3674.683,
        tp3=3679.715,
        sl_pips=33.6,
        tp_pips=(25.2, 50.3, 100.7),
        tp_rr=(0.75, 1.5, 3.0),
    )


def candles(n: int, start: float = 3666.0, step: int = 180, wave: float = 3.0) -> list:
    rows, t = [], 1_797_000_000
    for i in range(n):
        o = start + wave * math.sin(i / 5)
        c = start + wave * math.sin((i + 1) / 5)
        rows.append([t + i * step, o, max(o, c) + 0.8, min(o, c) - 0.8, c])
    return rows


def bars_by_tf() -> dict:
    return {
        "1": candles(300, wave=1.0),
        "3": candles(300),
        "5": candles(300, wave=5.0),
        "15": candles(120, wave=9),
    }


def overlaps(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def faint(pixel: tuple) -> bool:
    """Background or watermark only: nothing brighter than the faint mark."""
    return max(pixel) <= 45


def pixels(png: bytes, box: tuple) -> list:
    with Image.open(io.BytesIO(png)) as image:
        rgb = image.convert("RGB")
        return [rgb.getpixel((x, y)) for x in range(box[0], box[2]) for y in range(box[1], box[3])]


@unittest.skipUnless(HAVE_MPL, "matplotlib or Pillow is not installed")
class ChartTests(unittest.TestCase):
    def test_png_signature_and_size_sell_and_buy(self) -> None:
        for sig in (sell(), buy()):
            png = asyncio.run(chart.render_signal_png(sig, bars=bars_by_tf()))
            self.assertIsNotNone(png)
            self.assertTrue(png.startswith(PNG))
            with Image.open(io.BytesIO(png)) as image:
                self.assertEqual(image.size, (2000, 1250))
                self.assertTrue(faint(image.getpixel((5, 5))[:3]))  # black canvas

    def test_labels_texts_and_title(self) -> None:
        texts = [t for t, _, _ in chart.labels_for(sell())]
        self.assertEqual(
            texts,
            ["SELL LIMIT  3,664.550", "SL  3,668.430", "TP1  3,661.640  0.75R", "TP2  3,658.730  1.5R",
             "TP3  3,652.910  3R"],
        )  # fmt: skip
        self.assertEqual(chart.labels_for(buy())[0][0], "BUY LIMIT  3,669.650")
        self.assertEqual(chart.title_for(sell(), "5"), "XAUUSD 5m  ·  Sell limit")
        self.assertEqual(chart.title_for(buy(), "3"), "XAUUSD 3m  ·  Buy limit")
        colours = dict(zip(texts, [c for _, _, c in chart.labels_for(sell())]))
        self.assertEqual(colours["SL  3,668.430"], theme.MUTED)
        self.assertEqual(colours["SELL LIMIT  3,664.550"], theme.INK)
        self.assertEqual(colours["TP1  3,661.640  0.75R"], theme.INK)

    def test_labels_do_not_overlap_even_when_levels_crowd(self) -> None:
        tight = Signal(
            ref="1797283260000S",
            side="SELL",
            symbol="XAUUSD",
            timeframe="3",
            entry=3664.55,
            sl=3664.75,
            tp1=3664.40,
            tp2=3664.25,
            tp3=3655.0,
            sl_pips=2.0,
            tp_pips=(1.5, 3.0, 95.5),
            tp_rr=(0.75, 1.5, 47.75),
        )
        for sig in (sell(), buy(), tight):
            result = chart.render(sig, bars_by_tf())
            boxes = [item["box"] for item in result["labels"]]
            self.assertEqual(len(boxes), 5)
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    self.assertFalse(overlaps(boxes[i], boxes[j]), (sig.ref, boxes[i], boxes[j]))
            for x0, y0, x1, y1 in boxes:  # inside the canvas, below the top line, left of the price axis
                self.assertGreaterEqual(x0, 0)
                self.assertLessEqual(x1, 2000 - chart.AXES_RIGHT_PAD)
                self.assertGreaterEqual(y0, 0)
                self.assertLessEqual(y1, 1250 - chart.HEADER_BOTTOM + 5)

    def test_header_pill_one_big_watermark_and_candle_colours(self) -> None:
        png = chart.render(sell(), bars_by_tf())["png"]
        red = cards._rgb(theme.RED)[:3]
        self.assertIn(red, pixels(png, (380, 65, 720, 72)), "the red side pill")
        self.assertTrue(any(min(p) > 200 for p in pixels(png, (60, 60, 380, 125))), "the pair, top left")
        self.assertTrue(any(min(p) > 200 for p in pixels(png, (1700, 50, 1940, 95))), "SOLIDUS, top right")
        # only the large mark in the middle: nothing is tiled over the header gap or the empty right side
        for box in ((900, 10, 1500, 180), (1450, 1060, 1990, 1240)):
            self.assertTrue(all(p == (0x0B, 0x0B, 0x0D) for p in pixels(png, box)), box)
        img = cards.new_canvas(2000, 1250)
        self.assertNotEqual(img.getpixel((770, 620)), (0x0B, 0x0B, 0x0D))  # the L of the large SOLIDUS
        self.assertTrue(all(faint(img.getpixel((x, 620))) for x in range(0, 2000, 5)))
        self.assertNotEqual(chart.DOWN.upper(), theme.RED.upper())

    def test_render_leaves_matplotlib_settings_alone(self) -> None:
        import matplotlib

        backend = matplotlib.get_backend()
        before = dict(matplotlib.rcParams)

        def refuse(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("process-wide matplotlib setting touched")

        with patch.object(matplotlib, "rc_context", refuse), patch.object(matplotlib, "use", refuse):
            result = chart.render(buy(), bars_by_tf())
        self.assertTrue(result["png"].startswith(PNG))
        self.assertEqual(dict(matplotlib.rcParams), before)
        self.assertEqual(matplotlib.get_backend(), backend)
        # dashes are drawn as plain segments, so they look the same whatever lines.scale_dashes says
        dashes = chart._dashes(0.0, 1.0, 100.0, on=10, off=10)
        for got, want in zip(dashes, [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9], strict=True):
            self.assertAlmostEqual(got, want)

    def test_timeframe_follows_pick_tf(self) -> None:
        result = chart.render(sell(), bars_by_tf())
        self.assertIn(result["tf"], chart.TF_NAMES)
        self.assertEqual(result["tf"], chart.pick_tf(bars_by_tf(), 3652.91, 3668.43))
        self.assertGreaterEqual(result["bars"], 24)
        only5 = {"5": candles(100)}
        self.assertEqual(chart.render(buy(), only5)["tf"], "5")

    def test_empty_or_bad_bars_give_none(self) -> None:
        for bars in ({}, {"3": []}, {"5": candles(3)}, {"5": [[1, 1, 1, 1, 1]] * 40}):
            self.assertIsNone(asyncio.run(chart.render_signal_png(sell(), bars=bars)), bars and list(bars))

    def test_flat_box_gives_none(self) -> None:
        flat = Signal("1S", "SELL", "XAUUSD", "3", 1.0, 1.0, 1.0, 1.0, 1.0, 0.0, (0, 0, 0), (0, 0, 0))
        self.assertIsNone(asyncio.run(chart.render_signal_png(flat, bars=bars_by_tf())))

    def test_fetch_path_uses_oanda_and_never_raises(self) -> None:
        from telegram_worker import tv_candles

        calls = []

        async def fake_fetch(symbol, timeframes=(), *args, **kwargs):
            calls.append((symbol, tuple(timeframes)))
            return bars_by_tf()

        with patch.object(tv_candles, "fetch_bars", fake_fetch):
            png = asyncio.run(chart.render_signal_png(sell()))
        self.assertTrue(png and png.startswith(PNG))
        self.assertEqual(calls[0][0], "OANDA:XAUUSD")
        self.assertIn("3", calls[0][1])

        async def broken(*args, **kwargs):
            raise ConnectionError("no network in tests")

        with patch.object(tv_candles, "fetch_bars", broken), self.assertLogs("solidus", "WARNING") as logs:
            self.assertIsNone(asyncio.run(chart.render_signal_png(sell())))
        self.assertIn("[SOLIDUS CHART]", logs.output[0])

    def test_spread_keeps_gap_and_bounds(self) -> None:
        ys = chart.spread([100.0, 101.0, 102.0, 103.0], 40, 0.0, 1000.0)
        self.assertTrue(all(b - a >= 39.5 for a, b in zip(ys, ys[1:])))
        self.assertLessEqual(chart.spread([990.0, 995.0], 40, 0.0, 1000.0)[-1], 1000.0)
        self.assertGreaterEqual(chart.spread([1.0, 5.0], 40, 0.0, 1000.0)[0], 0.0)


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class CardsTests(unittest.TestCase):
    def test_canvas_header_table_footer_png(self) -> None:
        img = cards.new_canvas()
        self.assertEqual(img.size, (cards.W, cards.H))
        self.assertTrue(faint(img.getpixel((10, 10))))
        y = cards.draw_header(img, "End of day", "Monday 14 December 2026")
        self.assertGreater(y, 150)
        self.assertLess(y, 300)
        rows = [["09:06", "SELL", "3,664.550", ("-1R", theme.RED)], ["10:00", "BUY", "3,600.000", "+0.75R"]]
        bottom = cards.draw_table(img, y + 20, ["Time", "Side", "Entry", "Result"], rows, accent_cols=[1])
        self.assertEqual(bottom, y + 20 + 62 * 3)
        self.assertEqual(cards.draw_table(img, 900, ["A"], [["x"]], header=False), 900 + 62)
        cards.draw_footer(img, "From the Solidus ledger")
        cards.draw_watermark(img)
        png = cards.to_png(img)
        self.assertTrue(png.startswith(PNG))
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.size, (2000, 1250))
            pixels_ = image.convert("RGB")
            colours = {pixels_.getpixel((x, yy)) for x in range(0, 2000, 3) for yy in range(0, 1250, 3)}
        self.assertTrue(any(c[0] > 180 and c[1] < 60 for c in colours))  # red accent drawn somewhere

    def test_table_rows_have_no_panels(self) -> None:
        img = cards.new_canvas(1200, 400)
        cards.draw_table(img, 20, ["Time", "Result"], [["09:06", "+1R"], ["10:00", "-1R"], ["11:00", "0R"]])
        # between the text columns every row is plain background: no zebra or filled panels
        for y in range(20 + 62 + 4, 20 + 62 * 4 - 4, 3):
            self.assertTrue(faint(img.getpixel((600, y))), y)

    def test_topbar_wordmark_left_context_right(self) -> None:
        img = cards.new_canvas(2000, 400)
        top = cards.draw_topbar(img, "Fri 11 Dec 2026")
        self.assertEqual(top, cards.CONTENT_TOP)
        band = [img.getpixel((x, y)) for x in range(cards.MARGIN, cards.MARGIN + 30) for y in range(60, 90)]
        self.assertIn(cards._rgb(theme.RED)[:3], band)  # the red bar starts on the margin
        right = [img.getpixel((x, cards.TOP_Y)) for x in range(1700, 2000 - cards.MARGIN)]
        self.assertTrue(any(min(p) > 90 for p in right))  # the context, muted, top right
        left, right_x = cards.draw_wordmark(img, 300, 200, size=24, align="right")
        self.assertEqual(right_x, 300)
        left, _ = cards.draw_wordmark(img, 300, 260, size=24, align="left")
        self.assertEqual(left, 300)

    def test_runs_caps_dot_and_hairline(self) -> None:
        img = cards.new_canvas(800, 300)
        runs = [("16", theme.INK, True), (" signals", theme.MUTED, False)]
        width = cards.draw_runs(img, (20, 100), runs, size=30)
        self.assertEqual(width, cards.runs_width(runs, 30))
        self.assertEqual(cards.draw_runs(img, (780, 160), runs, size=30, align="r"), width)
        caps = cards.draw_caps(img, (20, 220), "End of day")
        self.assertEqual(caps, cards.caps_width("End of day"))
        self.assertGreater(caps, cards.text_width("END OF DAY", cards.LABEL, True))  # tracked
        cards.dot(img, 700, 50, 9)
        self.assertEqual(img.getpixel((700, 50)), cards._rgb(theme.RED)[:3])
        cards.dot(img, 740, 50, 9, filled=False)
        self.assertTrue(faint(img.getpixel((740, 50))))  # hollow
        cards.hairline(img, 280)
        self.assertNotEqual(img.getpixel((400, 280)), (0x0B, 0x0B, 0x0D))

    def test_text_helpers(self) -> None:
        self.assertGreater(cards.text_width("SOLIDUS", 40, True), cards.text_width("SOLIDUS", 20, True))
        long = "A long line that must shrink to fit" * 3
        size = cards.fit_size(long, 60, 400)
        self.assertEqual(size, 14)  # floor reached; the text is then clipped
        clipped = cards.clip_text(long, size, 400)
        self.assertTrue(clipped.endswith("..."))
        self.assertLessEqual(cards.text_width(clipped, size), 400)
        self.assertEqual(cards.clip_text("short", 20, 400), "short")
        self.assertLessEqual(cards.draw_text(cards.new_canvas(500, 100), (0, 0), long, max_width=400), 400)
        img = cards.new_canvas(400, 200)
        width = cards.draw_text(img, (10, 10), "Hello", size=30, max_width=50)
        self.assertLessEqual(width, 60)
        left, right = cards.draw_wordmark(img, 200, 20, size=20)
        self.assertLess(left, right)

    def test_odd_input_does_not_raise(self) -> None:
        img = cards.new_canvas(800, 600)
        self.assertEqual(cards.draw_table(img, 100, [], []), 100)
        bottom = cards.draw_table(img, 100, ["A", "B"], [["only one cell"], ["x" * 200, "y"]])
        self.assertEqual(bottom, 100 + 62 * 3)
        cards.draw_header(img, "", "")
        cards.draw_footer(img, "")
        cards.draw_footer(img, "", right="")
        cards.draw_topbar(img, "x" * 300)
        cards.draw_runs(img, (0, 0), [])
        cards.draw_caps(img, (0, 0), "")


class ImportWithoutPillow(unittest.TestCase):
    """Review S1: CI has no Pillow and no matplotlib; the modules must still import."""

    def test_modules_import_when_pillow_and_matplotlib_are_missing(self) -> None:
        code = (
            "import sys, types\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "package = types.ModuleType('telegram_worker')\n"
            f"package.__path__ = [{str(ROOT / 'telegram_worker')!r}]\n"
            "sys.modules['telegram_worker'] = package\n"
            "for name in ('PIL', 'matplotlib', 'numpy'):\n"
            "    sys.modules[name] = None\n"
            "from telegram_worker.solidus import cards, chart, eod, news\n"
            "try:\n"
            "    cards.new_canvas()\n"
            "except ImportError:\n"
            "    print('drawing needs Pillow')\n"
            "print('imported')\n"
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["drawing", "needs", "Pillow", "imported"])


if __name__ == "__main__":
    unittest.main()
