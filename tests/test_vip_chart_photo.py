"""Exposed | VIP signal photo (11 Dec 2026): blue/white emojis with safe fallbacks, the chart renderer,
the TradingView candle socket (captured frames, fake sockets only) and the relay's photo-or-text send.

Nothing here touches the network or Telegram: every client and socket is a fake."""

import asyncio
import importlib.util
import io
import json
import logging
import sys
import tempfile
import types
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
# Load pure modules without executing a production worker or loading sessions.
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import samgtrades_house_formatter as house
from telegram_worker import samgtrades_relay as relay
from telegram_worker import state_store
from telegram_worker import tv_candles as tv

try:  # Pillow/matplotlib/numpy are worker dependencies; CI installs them only once its workflow lists them
    from PIL import Image
    from telegram_worker import vip_signal_chart as chart
except ImportError:  # pragma: no cover
    chart = None  # type: ignore[assignment]
from telethon.tl.types import MessageEntityCustomEmoji

HAVE_WEBSOCKETS = importlib.util.find_spec("websockets") is not None

DIAMOND_ID, TICK_ID = 5427168083074628963, 5206607081334906820
D, T, X, S, W = "\U0001f48e", "✔️", "❌", "⏹️", "\U0001f539"
LOGGER = "wholechat-4281603170-to-3743381585"
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "tradingview_frames_20261211.json").read_text("utf-8"))

SIGNAL = """🎯 SIGNAL ALERT
SELL LIMIT — XAUUSD

📊 Timeframe: 3

💰 Entry: 4183.955
🛑 SL: 4187.810 (38.6 pips)

✅ TP1: 4180.100 (38.6 pips, 0.75R)
✅ TP2: 4174.317 (96.4 pips, 1.5R)
✅ TP3: 4159.320 (246.4 pips, 13.43R)

Trade responsibly! 📈

🔑 Ref: 1790863020000S"""
TP1 = "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 4180.100 (+38.6 pips)\n\nConsider moving SL to break even 🔒"


class Registry:
    """The live registry's shape: Saved Messages aliases, custom emoji entities at their offsets."""

    def __init__(self, entries):
        self.entries = dict(entries)

    def get(self, alias):
        for key, value in self.entries.items():
            if key.casefold() == alias.casefold():
                return value
        return None

    def render(self, template):
        alias = template[1:-1]
        entry = self.get(alias)
        if not entry:
            return template, []
        text = entry["fallback"]
        return text, [MessageEntityCustomEmoji(0, house._utf16_len(text), entry["document_id"])]


def production_registry(**extra):
    entries = {
        "Boom": {"fallback": "💥", "document_id": 11},
        "GreenTick": {"fallback": "✅", "document_id": 12},
        "RedCross": {"fallback": X, "document_id": 13},
        "Warning": {"fallback": W, "document_id": 14},
    }
    entries.update(extra)
    return Registry(entries)


def emoji_spans(text, entities):
    raw = text.encode("utf-16-le")
    return [
        (raw[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le"), e.document_id)
        for e in entities
        if isinstance(e, MessageEntityCustomEmoji)
    ]


class EmojiTests(unittest.TestCase):
    def test_signal_is_blue_and_white_with_a_red_stop(self):
        text, entities, kind = house.format_samgtrades_text(SIGNAL, None, production_registry())
        self.assertEqual(kind, "signal")
        self.assertEqual(
            text,
            f"{D} XAUUSD SELL LIMIT\nPending · wait for price to rise to entry\n\n"
            "ENTRY = 4183.955\n\n"
            f"TP1{T} = 4180.100 (+0.75 RR)\nTP2{T} = 4174.317 (+1.5 RR)\n"
            f"TP3{T} = 4159.320 (+13.43 RR)\n\nSL{X} = 4187.810 (-1.0 RR)\n\n"
            f"{W} NOT FINANCIAL ADVICE {W}",
        )
        self.assertEqual(
            emoji_spans(text, entities),
            [
                (D, DIAMOND_ID),
                (T, TICK_ID),
                (T, TICK_ID),
                (T, TICK_ID),
                (X, 13),
            ],  # the blue disclaimer marks are plain unicode
        )
        for banned in ("💥", "✅", "🔥"):
            self.assertNotIn(banned, text)

    def test_updates_use_the_blue_set(self):
        registry = production_registry()
        cases = [
            (
                "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 4183.955.",
                f"{D} ZONE TRIGGERED/ACTIVATED",
                DIAMOND_ID,
            ),
            (TP1, f"{T} TP1 HIT — +38.6 PIPS (+0.75 RR)", TICK_ID),
            (
                "✅ TP2 HIT — XAUUSD\n\nTake Profit reached (+96.4 pips)",
                f"{T} TP2 HIT — +96.4 PIPS (+1.5 RR)",
                TICK_ID,
            ),
            (
                "✅ TP3 HIT — XAUUSD\n\nTake Profit reached (+246.4 pips)",
                f"{D} TP3 HIT — +246.4 PIPS (+13.43 RR)",
                DIAMOND_ID,
            ),
            (
                "🛑 SL HIT — XAUUSD\n\nStop Loss reached (-38.6 pips)",
                f"{X} SL HIT — -38.6 PIPS (-1.0 RR)",
                13,
            ),
            ("🚫 CANCELLED — XAUUSD SELL\n\nLevel no longer valid.", f"{S} TRADE CANCELLED", None),
        ]
        for source, first_line, document_id in cases:
            text, entities, kind = house.format_samgtrades_text(source, None, registry, parent_text=SIGNAL)
            self.assertEqual((kind, text.splitlines()[0]), ("update", first_line), source)
            ids = [e.document_id for e in entities if isinstance(e, MessageEntityCustomEmoji)]
            self.assertEqual(ids, [document_id] if document_id else [], source)

    def test_shared_classifier_aliases_are_mapped(self):
        cases = {
            ("Boom", "ANYTHING"): "DIAMOND",
            ("GreenTick", "TP1 HIT"): "VERY_GOOD",
            ("GreenTick", "TP HIT"): "VERY_GOOD",
            ("GreenTick", "TP2 & TP3 HIT"): "DIAMOND",
            ("GreenTick", "TP4 HIT"): "DIAMOND",
            ("GreenTick", "MOVE SL TO BREAKEVEN"): "VERY_GOOD",
            ("GreenTick", "ZONE TRIGGERED/ACTIVATED"): "DIAMOND",
            ("RedCross", "SL HIT"): "RedCross",
            ("RedCross", "PENDING ORDER CANCELLED"): "BLUE_STOP",
            ("Warning", "CLOSE TRADE NOW"): "BLUE_NOTE",
        }
        for (alias, head), expected in cases.items():
            self.assertEqual(house.blue_alias(alias, head), expected, (alias, head))

    def test_registry_alias_wins_over_the_built_in_id(self):
        registry = production_registry(diamond={"fallback": "🔷", "document_id": 99})
        text, entities, _ = house.format_samgtrades_text(SIGNAL, None, registry)
        self.assertTrue(text.startswith("🔷 XAUUSD SELL LIMIT"))
        self.assertEqual(emoji_spans(text, entities)[0], ("🔷", 99))

    def test_missing_aliases_fall_back_to_plain_unicode(self):
        empty = Registry({})
        with patch.dict(house.EMOJIS, {"DIAMOND": (D, None), "VERY_GOOD": (T, None)}):
            for alias, plain in (("DIAMOND", D), ("VERY_GOOD", T), ("RedCross", X), ("BLUE_STOP", S)):
                self.assertEqual(house.render_emoji(empty, alias), (plain, []), alias)
            text, entities = house.style_update(empty, "{GreenTick} TP1 HIT")
        self.assertEqual(text, f"{T} TP1 HIT\nSecure partials · consider SL to breakeven")
        self.assertEqual(emoji_spans(text, entities), [])
        self.assertEqual(house.render_emoji(empty, "NoSuchAlias"), ("", []))
        self.assertEqual(house.render_emoji(None, "Warning"), ("⚠️", []))
        self.assertEqual(house.render_emoji(None, "BLUE_NOTE"), (W, []))

    def test_broken_registry_never_breaks_a_post(self):
        class Broken:
            def get(self, alias):
                raise RuntimeError("registry file corrupt")

        class Unrendered(Registry):
            def render(self, template):
                return template, []

        self.assertEqual(house.render_emoji(Broken(), "RedCross"), (X, []))
        self.assertEqual(house.render_emoji(Unrendered({"RedCross": {}}), "RedCross"), (X, []))
        text, entities = house.render_emoji(Broken(), "DIAMOND")
        self.assertEqual((text, [e.document_id for e in entities]), (D, [DIAMOND_ID]))

    def test_registry_ready_needs_only_the_aliases_still_read_from_it(self):
        self.assertTrue(house.registry_ready(Registry({"RedCross": {"x": 1}, "Warning": {"x": 1}})))
        self.assertFalse(house.registry_ready(Registry({"RedCross": {"x": 1}})))
        self.assertFalse(house.registry_ready(None))

        class Broken:
            def get(self, alias):
                raise RuntimeError("boom")

        self.assertFalse(house.registry_ready(Broken()))

    def test_env_can_switch_a_built_in_id_off(self):
        with patch.dict("os.environ", {"CUSTOM_EMOJI_DIAMOND": ""}):
            self.assertIsNone(house._env_id("CUSTOM_EMOJI_DIAMOND", "5427168083074628963"))
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(house._env_id("CUSTOM_EMOJI_DIAMOND", "5427168083074628963"), DIAMOND_ID)

    def test_template_without_a_leading_alias_keeps_its_text(self):
        text, entities = house.style_update(production_registry(), "plain __words__ {Warning}")
        self.assertEqual(text, f"plain __words__ {W}")
        self.assertEqual(emoji_spans(text, entities), [(W, 14)])

    def test_startup_self_test_passes(self):
        self.assertEqual(house.run_self_test(), (1, 6))


def candles(n=120, start=4170.0, step=60, t0=1_797_000_000, wiggle=1.5):
    """Deterministic synthetic candles drifting up toward the entry."""
    rows, price = [], start
    for i in range(n):
        open_ = price
        close = open_ + (0.25 if i % 3 else -0.4)
        high, low = max(open_, close) + wiggle, min(open_, close) - wiggle
        rows.append([t0 + i * step, open_, high, low, close])
        price = close
    return rows


def bars_by_tf():
    return {"1": candles(), "5": candles(step=300, wiggle=3), "15": candles(step=900, wiggle=5)}


@unittest.skipUnless(chart, "Pillow, matplotlib and numpy are not installed")
class ChartTests(unittest.TestCase):
    def test_render_signal_produces_the_png(self):
        result = chart.render_signal(
            "XAUUSD",
            "SELL",
            4183.955,
            4187.81,
            [4180.1, 4174.317, 4159.32],
            bars_by_tf(),
            rr_labels=["0.75R", "1.5R", "13.43R"],
        )
        self.assertTrue(result["png"].startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(io.BytesIO(result["png"])) as image:
            self.assertEqual(image.size, (chart.WIDTH, chart.HEIGHT))
            # Blue/white: the top-left corner is white, and the chart has the house blue in it.
            rgb = image.convert("RGB")
            self.assertEqual(rgb.getpixel((5, 5)), (255, 255, 255))
            colours = {colour for _, colour in rgb.getcolors(maxcolors=1 << 20)}
            self.assertIn((0x29, 0x62, 0xFF), colours)
        self.assertIn(result["tf"], chart.TF_NAMES)
        self.assertGreaterEqual(result["bars"], 24)

    def test_labels_use_the_signal_rr_and_order(self):
        labels = chart._labels("XAUUSD", "buy", "STOP", 100.0, 99.0, [101.0, 102.5, 103.0], ["0.75R", None])
        self.assertEqual(
            [text for text, _, _ in labels],
            ["BUY STOP  100.00", "SL  99.00", "TP1  101.00  0.75R", "TP2  102.50  2.5R", "TP3  103.00  3R"],
        )

    def test_order_name_and_forced_timeframe(self):
        with patch.object(chart, "draw_chart", return_value=b"png") as draw:
            result = chart.render_signal(
                "XAUUSD", "buy", 4100, 4095, [4110], bars_by_tf(), order="now", tf="5"
            )
            self.assertEqual((result["tf"], result["png"]), ("5", b"png"))
            self.assertEqual(draw.call_args.args[7], "XAUUSD 5M  ·  Buy now")
            chart.render_signal("XAUUSD", "buy", 4100, 4095, [4110], bars_by_tf(), order="weird", tf="5")
            self.assertEqual(draw.call_args.args[2], "LIMIT")

    def test_bad_inputs_raise(self):
        with self.assertRaises(ValueError):
            chart.render_signal("XAUUSD", "buy", 4100, 4095, [], bars_by_tf())
        with self.assertRaises(ValueError):
            chart.pick_tf(bars_by_tf(), 4100, 4100)
        with self.assertRaises(ValueError):
            chart.pick_tf({"5": candles(3)}, 4100, 4110)
        flat = [[i, 1.0, 1.0, 1.0, 1.0] for i in range(40)]
        with self.assertRaises(ValueError):
            chart.pick_tf({"5": flat}, 4100, 4110)

    def test_pick_tf_prefers_full_histories_and_box_size(self):
        short_only = {"1": candles(10), "60": candles(10, step=3600, wiggle=20)}
        self.assertIn(chart.pick_tf(short_only, 4160, 4200), ("1", "60"))
        mixed = {"1": candles(10), "15": candles(60, step=900, wiggle=5)}
        self.assertEqual(chart.pick_tf(mixed, 4160, 4200), "15")

    def test_price_formatting(self):
        self.assertEqual(chart.price("XAUUSD", 4183.955), "4,183.955")
        self.assertEqual(chart.price("XAUUSD", 4180.1), "4,180.10")
        self.assertEqual(chart.price("FOREXCOM:EURUSD", 1.1), "1.10000")
        self.assertEqual(chart.price("XYZ", 1e-7), "0.00")
        self.assertEqual(chart.decimals("EURUSD"), 5)
        self.assertEqual(chart.rr_text(100, 99, 102), "2R")
        self.assertEqual(chart.rr_text(100, 99, 101.333), "1.33R")

    def test_close_labels_are_pushed_apart_inside_the_plot(self):
        ys = chart.spread([100.0, 101.0, 102.0], 36, 0.0, 1000.0)
        self.assertTrue(all(b - a >= 35.5 for a, b in zip(ys, ys[1:])))
        self.assertAlmostEqual(sum(ys) / 3, 101.0, places=3)
        self.assertEqual(chart.spread([990.0, 995.0], 36, 0.0, 1000.0)[-1], 1000.0)
        self.assertEqual(chart.spread([1.0, 5.0], 36, 0.0, 1000.0)[0], 0.0)

    def test_window_shows_at_least_24_candles(self):
        rows = chart.tf_rows({"5": candles(100)}, "5")
        bars, lo, hi = chart.signal_window(rows, 4170, 4180)
        self.assertGreaterEqual(len(bars), 24)
        self.assertLess(lo, 4170)
        self.assertGreater(hi, 4180)
        ylim = chart.fit_ylim(bars, lo, hi, 10)
        self.assertLess(ylim[0], lo)

    def test_missing_logo_and_fonts_still_render(self):
        rows = chart.tf_rows({"5": candles(40)}, "5")
        with patch.object(chart, "LOGO", Path("/nonexistent/logo.png")), patch.object(
            chart, "REGULAR", "/nonexistent/regular.ttf"
        ), patch.object(chart, "BOLD", "/nonexistent/bold.ttf"):
            png = chart.draw_chart("XAUUSD", "buy", "LIMIT", 4180, 4175, [4185], rows, "t", (4160.0, 4200.0))
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_black_logo_keeps_alpha(self):
        source = Image.new("RGBA", (40, 10), (255, 255, 255, 200))
        faded = chart.black_logo(source, 20, 0.5)
        self.assertEqual(faded.size, (20, 5))
        self.assertEqual(faded.getpixel((10, 2)), (0, 0, 0, 100))


def fixture_frames(session_ids):
    """The captured frames with the fixture's session ids swapped for the ones fetch_bars opened."""
    by_tf = {tf: cs for cs, tf in FIXTURE["sessions"].items()}
    out = []
    for raw in FIXTURE["frames"]:
        for tf, new in session_ids.items():
            raw = raw.replace(by_tf[tf], new)
        out.append(raw)
    return out


class FakeSocket:
    def __init__(self, frames=None, error=None, as_bytes=False):
        self.frames = frames
        self.error = error
        self.as_bytes = as_bytes
        self.sent = []
        self.closed = False

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        if self.frames is None:
            sessions = {}
            for message in self.sent:
                body = json.loads(tv.split_frames(message)[0])
                if body["m"] == "create_series":
                    sessions[body["p"][4]] = body["p"][0]
            self.frames = fixture_frames(sessions)
            if self.error:
                self.frames.insert(1, tv.frame(self.error, ["cs_x", "sds_sym_1", "invalid symbol"]))
        if not self.frames:
            raise ConnectionError("socket closed")
        raw = self.frames.pop(0)
        return raw.encode() if self.as_bytes else raw

    async def close(self):
        self.closed = True


class CandleTests(unittest.TestCase):
    def test_parser_reads_captured_frames(self):
        collector = tv.Collector(FIXTURE["sessions"])
        replies = []
        for raw in FIXTURE["frames"]:
            replies += collector.feed(raw)
        self.assertTrue(collector.done)
        self.assertEqual(replies, ["~m~4~m~~h~7"])
        self.assertEqual(sorted(collector.out), sorted(tv.TIMEFRAMES))
        self.assertEqual(collector.out["5"][-2], [1797003300.0, 3705.74, 3705.825, 3697.3, 3698.955])
        # The last 5M bar (opened 1797003600) was still forming at capture time.
        closed = tv.finished(collector.out["5"], "5", FIXTURE["captured_at"])
        self.assertEqual([row[0] for row in closed][-1], 1797003300.0)

    def test_fetch_bars_one_connection_every_timeframe(self):
        socket = FakeSocket()
        bars = asyncio.run(
            tv.fetch_bars(
                "XAUUSD", connect=AsyncMock(return_value=socket), clock=lambda: FIXTURE["captured_at"]
            )
        )
        self.assertEqual(sorted(bars), sorted(tv.TIMEFRAMES))
        self.assertTrue(all(len(rows) == 3 for rows in bars.values()))  # forming bar dropped on each
        first = [json.loads(tv.split_frames(m)[0]) for m in socket.sent[:4]]
        self.assertEqual(first[0], {"m": "set_auth_token", "p": ["unauthorized_user_token"]})
        self.assertEqual(first[2]["p"][2], '={"symbol": "FOREXCOM:XAUUSD", "adjustment": "splits"}')
        self.assertEqual(first[3]["p"][1:], ["sds_1", "s1", "sds_sym_1", "1", 300, ""])
        self.assertIn("~m~4~m~~h~7", socket.sent)  # heartbeat echoed
        self.assertTrue(socket.closed)

    def test_bytes_frames_are_decoded(self):
        bars = asyncio.run(
            tv.fetch_bars(
                "XAUUSD", ("5",), connect=AsyncMock(return_value=FakeSocket(as_bytes=True)), clock=lambda: 2e9
            )
        )
        self.assertEqual(list(bars), ["5"])

    def test_errors_raise_and_close_the_socket(self):
        socket = FakeSocket(error="symbol_error")
        with self.assertRaises(tv.CandleError):
            asyncio.run(tv.fetch_bars("XAUUSD", connect=AsyncMock(return_value=socket)))
        self.assertTrue(socket.closed)
        socket = FakeSocket(frames=[])
        with self.assertRaises(ConnectionError):
            asyncio.run(tv.fetch_bars("XAUUSD", connect=AsyncMock(return_value=socket)))
        self.assertTrue(socket.closed)

    def test_irrelevant_messages_are_ignored(self):
        collector = tv.Collector({"cs_a": "5"})
        for body in (
            {"m": "timescale_update", "p": ["cs_other", {"sds_1": {"s": []}}]},
            {"m": "timescale_update", "p": ["cs_a", {"sds_2": {}}]},
            {"m": "timescale_update", "p": ["cs_a"]},
            {"m": "du", "p": ["cs_a", {}]},
            {"session_id": "x"},
        ):
            text = json.dumps(body)
            self.assertEqual(collector.feed(f"~m~{len(text)}~m~{text}"), [])
        self.assertFalse(collector.done)
        self.assertEqual(collector.out, {})

    def test_symbol_mapping(self):
        self.assertEqual(tv.tv_symbol("xauusd"), "FOREXCOM:XAUUSD")
        self.assertEqual(tv.tv_symbol("EUR/USD"), "FOREXCOM:EURUSD")
        self.assertEqual(tv.tv_symbol("OANDA:XAUUSD"), "OANDA:XAUUSD")

    @unittest.skipUnless(HAVE_WEBSOCKETS, "websockets is not installed")
    def test_default_connect_uses_the_public_socket(self):
        import websockets.asyncio.client as client

        with patch.object(client, "connect", AsyncMock(return_value="socket")) as connect:
            self.assertEqual(asyncio.run(tv._default_connect()), "socket")
        self.assertEqual(connect.call_args.args, (tv.URL,))
        self.assertEqual(connect.call_args.kwargs["origin"], "https://www.tradingview.com")


def msg(mid, text, reply_to=None, media=None):
    reply = SimpleNamespace(reply_to_msg_id=reply_to) if reply_to else None
    return SimpleNamespace(id=mid, message=text, entities=None, reply_to=reply, media=media, grouped_id=None)


class Client:
    def __init__(self, fail_photo=False):
        self.calls = []
        self.fail_photo = fail_photo
        self.next_id = 700
        self.photo_existed = None

    def _sent(self):
        self.next_id += 1
        return SimpleNamespace(id=self.next_id)

    async def send_file(
        self, chat, file, caption=None, formatting_entities=None, parse_mode=None, reply_to=None
    ):
        self.photo_existed = Path(file).exists() if isinstance(file, str) else None
        if self.fail_photo:
            raise RuntimeError("PHOTO_INVALID_DIMENSIONS")
        self.calls.append(("photo", chat, file, caption, formatting_entities, reply_to))
        return self._sent()

    async def send_message(self, chat, text, formatting_entities=None, parse_mode=None, reply_to=None, **_):
        self.calls.append(("text", chat, text, formatting_entities, reply_to))
        return self._sent()

    async def get_messages(self, chat, ids=None, limit=None):
        return None


class RelayPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name)
        self.map = {}
        relay._SIGNAL_TEXTS.clear()
        guard = state_store.SendGuard()
        guard.registered = True
        patcher = patch.object(relay, "SENDS", guard)
        patcher.start()
        self.addCleanup(patcher.stop)

    def deliver(self, client, message):
        return asyncio.run(
            relay._deliver_unit(
                client,
                [message],
                self.map,
                self.data_dir / relay.MAP_FILENAME,
                self.data_dir,
                production_registry(),
                asyncio.Lock(),
                relay.log,
                "live",
            )
        )

    def test_signal_goes_out_as_one_photo_with_the_caption(self):
        client = Client()
        render = AsyncMock(return_value=b"\x89PNG fake")
        with patch.object(relay, "_signal_chart_png", render), self.assertLogs(LOGGER, "WARNING") as logs:
            self.assertEqual(self.deliver(client, msg(10, SIGNAL)), "sent")
        ((kind, chat, path, caption, entities, reply_to),) = client.calls
        self.assertEqual((kind, chat, reply_to), ("photo", relay.DEST_CHAT, None))
        self.assertTrue(path.endswith(".png") and client.photo_existed)
        self.assertFalse(Path(path).exists())  # the temporary PNG is removed after the send
        expected, expected_entities, _ = house.format_samgtrades_text(SIGNAL, None, production_registry())
        self.assertEqual(caption, expected)
        self.assertIn("ENTRY = 4183.955", caption)
        self.assertIn("TP3✔️ = 4159.320 (+13.43 RR)", caption)
        self.assertEqual(emoji_spans(caption, entities), emoji_spans(expected, expected_entities))
        self.assertEqual(self.map, {"10": 701})
        parsed = render.call_args.args[0]
        self.assertEqual((parsed["direction"], parsed["kind"], parsed["sl"]), ("SELL", "LIMIT", "4187.810"))
        self.assertTrue(
            any("[WHOLECHAT SIGNAL PHOTO] source_msg=10 dest_msg=701" in line for line in logs.output)
        )

    def test_reply_threads_under_the_photo_signal(self):
        client = Client()
        with patch.object(relay, "_signal_chart_png", AsyncMock(return_value=b"png")):
            self.deliver(client, msg(10, SIGNAL))
            self.deliver(client, msg(11, TP1, reply_to=10))
        kind, chat, text, entities, reply_to = client.calls[1]
        self.assertEqual((kind, reply_to), ("text", 701))
        self.assertEqual(text.splitlines()[0], f"{T} TP1 HIT — +38.6 PIPS (+0.75 RR)")
        self.assertEqual(self.map, {"10": 701, "11": 702})

    def assert_text_fallback(self, client, logs, stage):
        ((kind, chat, text, entities, reply_to),) = [call for call in client.calls if call[0] == "text"]
        expected, _, _ = house.format_samgtrades_text(SIGNAL, None, production_registry())
        self.assertEqual((kind, chat, text, reply_to), ("text", relay.DEST_CHAT, expected, None))
        self.assertTrue(
            any(f"[WHOLECHAT CHART FALLBACK] source_msg=10 stage={stage}" in line for line in logs.output),
            logs.output,
        )
        self.assertEqual(self.map, {"10": client.next_id})

    def test_render_timeout_sends_text(self):
        async def slow(parsed):
            await asyncio.sleep(5)

        client = Client()
        with patch.object(relay, "_signal_chart_png", slow), patch.object(
            relay, "CHART_TIMEOUT_SECONDS", 0.05
        ), self.assertLogs(LOGGER, "WARNING") as logs:
            self.assertEqual(self.deliver(client, msg(10, SIGNAL)), "sent")
        self.assert_text_fallback(client, logs, "render TimeoutError")

    def test_render_error_sends_text(self):
        client = Client()
        failing = AsyncMock(side_effect=tv.CandleError("tradingview symbol_error"))
        with patch.object(relay, "_signal_chart_png", failing), self.assertLogs(LOGGER, "WARNING") as logs:
            self.deliver(client, msg(10, SIGNAL))
        self.assert_text_fallback(client, logs, "render CandleError")

    def test_photo_send_error_sends_text(self):
        client = Client(fail_photo=True)
        with patch.object(relay, "_signal_chart_png", AsyncMock(return_value=b"png")), self.assertLogs(
            LOGGER, "WARNING"
        ) as logs:
            self.deliver(client, msg(10, SIGNAL))
        self.assert_text_fallback(client, logs, "send RuntimeError")
        self.assertFalse(list((self.data_dir / "wholechat_media_cache").glob("*.png")))

    def test_photo_send_returning_nothing_sends_text(self):
        client = Client()

        async def nothing(*args, **kwargs):
            return None

        client.send_file = nothing
        with patch.object(relay, "_signal_chart_png", AsyncMock(return_value=b"png")):
            self.deliver(client, msg(10, SIGNAL))
        self.assertEqual([call[0] for call in client.calls], ["text"])

    def test_long_caption_sends_text(self):
        client = Client()
        with patch.object(relay, "_signal_chart_png", AsyncMock(return_value=b"png")) as render, patch.object(
            relay, "CAPTION_LIMIT", 20
        ), self.assertLogs(LOGGER, "WARNING") as logs:
            self.deliver(client, msg(10, SIGNAL))
        render.assert_not_called()
        self.assert_text_fallback(client, logs, "caption reason=too_long")

    def test_updates_and_chat_stay_text_and_source_media_is_kept(self):
        client = Client()
        render = AsyncMock(return_value=b"png")
        source_photo = object()
        with patch.object(relay, "_signal_chart_png", render):
            self.deliver(client, msg(20, "Good morning team"))
            self.deliver(client, msg(21, SIGNAL, media=source_photo))
        render.assert_not_called()
        self.assertEqual([call[0] for call in client.calls], ["text", "photo"])
        self.assertIs(client.calls[1][2], source_photo)

    @unittest.skipUnless(chart, "Pillow, matplotlib and numpy are not installed")
    def test_chart_png_from_candles(self):
        parsed = house.parse_samgtrades_signal(SIGNAL)
        bars = {"1": candles(), "5": candles(step=300, wiggle=3)}
        with patch.object(
            relay.tv_candles, "fetch_bars", AsyncMock(return_value=bars)
        ) as fetch, patch.object(chart, "render_signal", wraps=chart.render_signal) as render:
            png = asyncio.run(relay._signal_chart_png(parsed))
        self.assertTrue(png.startswith(b"\x89PNG"))
        fetch.assert_awaited_once_with("XAUUSD")
        self.assertEqual(
            render.call_args.kwargs, {"order": "LIMIT", "rr_labels": ["0.75R", "1.5R", "13.43R"]}
        )
        self.assertEqual(render.call_args.args[1:5], ("SELL", "4183.955", "4187.810", parsed["tps"]))

    def test_rr_labels_as_posted(self):
        parsed = {"rrs": [Decimal("1"), Decimal("2.50"), None, Decimal("0.333333")]}
        self.assertEqual(relay._chart_rr_labels(parsed), ["1R", "2.5R", None, "0.33R"])
        self.assertEqual(relay._chart_rr_labels({}), [])

    def test_warm_up_logs_when_the_chart_cannot_load(self):
        asyncio.run(relay._warm_chart(relay.log))  # loads fine: nothing logged
        with patch.object(relay, "CHART_MODULE", "telegram_worker.no_such_chart"), self.assertLogs(
            LOGGER, "WARNING"
        ) as logs:
            asyncio.run(relay._warm_chart(relay.log))
        self.assertTrue(
            any("[WHOLECHAT CHART UNAVAILABLE] ModuleNotFoundError" in line for line in logs.output)
        )


class PhotoCaptionRestyleTests(unittest.TestCase):
    def test_restyle_edits_a_photo_signal_caption(self):
        """Telethon's edit_message on a photo edits its caption; the relay passes the caption text."""
        edits = []
        photo = SimpleNamespace(
            id=501, message="💥 XAUUSD SELL LIMIT old caption", entities=None, media=object()
        )

        class EditClient:
            async def edit_message(self, chat, mid, text, formatting_entities=None):
                edits.append((chat, mid, text, formatting_entities))

        outcome = asyncio.run(
            relay._restyle_one(EditClient(), photo, msg(10, SIGNAL), production_registry(), relay.log)
        )
        self.assertEqual(outcome, "edited")
        ((chat, mid, text, entities),) = edits
        self.assertEqual((chat, mid), (relay.DEST_CHAT, 501))
        self.assertTrue(text.startswith(f"{D} XAUUSD SELL LIMIT"))
        photo.message, photo.entities = text, entities
        self.assertEqual(
            asyncio.run(
                relay._restyle_one(EditClient(), photo, msg(10, SIGNAL), production_registry(), relay.log)
            ),
            "unchanged",
        )


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
