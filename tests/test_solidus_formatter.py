"""Solidus alert parser and red and black house formatter (telegram_worker/solidus/formatter.py)."""

import os
import re
import unittest
from unittest import mock

from telethon.tl.types import (
    MessageEntityBold,
    MessageEntityCode,
    MessageEntityCustomEmoji,
    MessageEntityItalic,
)

from telegram_worker.solidus import emoji
from telegram_worker.solidus import formatter as fmt
from telegram_worker.solidus.types import Formatted, Signal, Update

REF = "1797283260000S"
# Exact texts of the f_msg* functions in samg-replica/pine/solidus_signal_engine.pine (lines 216-231).
PINE = {
    "signal": "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3664.550\n"
    "🛑 SL: 3668.430 (38.8 pips)\n\n✅ TP1: 3661.640 (29.1 pips, 0.75R)\n✅ TP2: 3658.730 (58.2 pips, 1.5R)\n"
    "✅ TP3: 3652.910 (116.4 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: " + REF,
    "fill": "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3664.550. Tracking has started.\n\n🔑 Ref: " + REF,
    "tp1": "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3661.640 (+29.1 pips)\n\n"
    "Consider moving SL to break even 🔒\n\n🔑 Ref: " + REF,
    "tp2": "✅ TP2 HIT — XAUUSD\n\nTake Profit reached at 3658.730 (+58.2 pips)\n\n"
    "Runner continues toward TP3 🏃\n\n🔑 Ref: " + REF,
    "tp3": "✅ TP3 HIT — XAUUSD\n\nFinal target reached at 3652.910 (+116.4 pips)\n\n"
    "Trade complete — all targets achieved 🎉\n\n🔑 Ref: " + REF,
    "sl": "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3668.430 (-38.8 pips)\n\n"
    "Trade closed — on to the next 🔁\n\n🔑 Ref: " + REF,
    "cancel": "🚫 CANCELLED — XAUUSD SELL\n\nLevel 3664.550 is no longer valid — a new range has formed.\n\n"
    "🔑 Ref: " + REF,
}

# 20 real rows of samg-replica/data/messages.csv (msg_id, kind, ref, expected prices, raw_text).
# The CSV stores each newline as " | "; csv_text() turns it back.
CSV_ROWS = [
    (
        3337,
        "sl",
        "1797219900000S",
        "3711.095",
        "🛑 SL HIT — XAUUSD |  | Stop Loss reached at 3711.095 (-30.6 pips) |  | Trade closed — on to the next 🔁 |  | 🔑 Ref: 1797219900000S",
    ),
    (
        3347,
        "signal",
        "1797251940000B",
        ("3689.500", "3686.235", "3691.949", "3694.398", "3708.590"),
        "🎯 SIGNAL ALERT | BUY LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3689.500 | 🛑 SL: 3686.235 (32.6 pips) |  | ✅ TP1: 3691.949 (24.5 pips, 0.75R) | ✅ TP2: 3694.398 (49 pips, 1.5R) | ✅ TP3: 3708.590 (190.9 pips, 5.85R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797251940000B",
    ),
    (
        3348,
        "cancel",
        "1797251940000B",
        "3689.500",
        "🚫 CANCELLED — XAUUSD BUY |  | Level 3689.500 is no longer valid — a new range has formed. |  | 🔑 Ref: 1797251940000B",
    ),
    (
        3349,
        "signal",
        "1797252840000B",
        ("3707.230", "3703.430", "3710.080", "3712.930", "3718.630"),
        "🎯 SIGNAL ALERT | BUY LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3707.230 | 🛑 SL: 3703.430 (38 pips) |  | ✅ TP1: 3710.080 (28.5 pips, 0.75R) | ✅ TP2: 3712.930 (57 pips, 1.5R) | ✅ TP3: 3718.630 (114 pips, 3R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797252840000B",
    ),
    (
        3351,
        "sl",
        "1797252840000B",
        "3703.430",
        "🛑 SL HIT — XAUUSD |  | Stop Loss reached at 3703.430 (-38 pips) |  | Trade closed — on to the next 🔁 |  | 🔑 Ref: 1797252840000B",
    ),
    (
        3356,
        "tp3",
        "1797254280000S",
        "3690.415",
        "✅ TP3 HIT — XAUUSD |  | Final target reached at 3690.415 (+208.4 pips) |  | Trade complete — all targets achieved 🎉 |  | 🔑 Ref: 1797254280000S",
    ),
    (
        3361,
        "signal",
        "1797263820000S",
        ("3677.175", "3681.055", "3674.265", "3671.355", "3665.140"),
        "🎯 SIGNAL ALERT | SELL LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3677.175 | 🛑 SL: 3681.055 (38.8 pips) |  | ✅ TP1: 3674.265 (29.1 pips, 0.75R) | ✅ TP2: 3671.355 (58.2 pips, 1.5R) | ✅ TP3: 3665.140 (120.4 pips, 3.1R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797263820000S",
    ),
    (
        3362,
        "fill",
        "1797263820000S",
        "3677.175",
        "✅ ZONE ACTIVE — XAUUSD SELL |  | Filled at 3677.175. Tracking has started. |  | 🔑 Ref: 1797263820000S",
    ),
    (
        3363,
        "tp1",
        "1797263820000S",
        "3674.265",
        "✅ TP1 HIT — XAUUSD |  | Take Profit reached at 3674.265 (+29.1 pips) |  | Consider moving SL to break even 🔒 |  | 🔑 Ref: 1797263820000S",
    ),
    (
        3364,
        "tp2",
        "1797263820000S",
        "3671.355",
        "✅ TP2 HIT — XAUUSD |  | Take Profit reached at 3671.355 (+58.2 pips) |  | Runner continues toward TP3 🏃 |  | 🔑 Ref: 1797263820000S",
    ),
    (
        3365,
        "tp3",
        "1797263820000S",
        "3665.140",
        "✅ TP3 HIT — XAUUSD |  | Final target reached at 3665.140 (+120.4 pips) |  | Trade complete — all targets achieved 🎉 |  | 🔑 Ref: 1797263820000S",
    ),
    (
        3366,
        "signal",
        "1797267600000S",
        ("3677.310", "3678.750", "3676.230", "3675.150", "3660.595"),
        "🎯 SIGNAL ALERT | SELL LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3677.310 | 🛑 SL: 3678.750 (14.4 pips) |  | ✅ TP1: 3676.230 (10.8 pips, 0.75R) | ✅ TP2: 3675.150 (21.6 pips, 1.5R) | ✅ TP3: 3660.595 (167.2 pips, 11.61R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797267600000S",
    ),
    (
        3367,
        "cancel",
        "1797267600000S",
        "3677.310",
        "🚫 CANCELLED — XAUUSD SELL |  | Level 3677.310 is no longer valid — a new range has formed. |  | 🔑 Ref: 1797267600000S",
    ),
    (
        3368,
        "signal",
        "1797268860000S",
        ("3664.625", "3667.850", "3662.206", "3659.788", "3654.430"),
        "🎯 SIGNAL ALERT | SELL LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3664.625 | 🛑 SL: 3667.850 (32.2 pips) |  | ✅ TP1: 3662.206 (24.2 pips, 0.75R) | ✅ TP2: 3659.788 (48.4 pips, 1.5R) | ✅ TP3: 3654.430 (102 pips, 3.16R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797268860000S",
    ),
    (
        3369,
        "fill",
        "1797268860000S",
        "3664.625",
        "✅ ZONE ACTIVE — XAUUSD SELL |  | Filled at 3664.625. Tracking has started. |  | 🔑 Ref: 1797268860000S",
    ),
    (
        3370,
        "tp1",
        "1797268860000S",
        "3662.206",
        "✅ TP1 HIT — XAUUSD |  | Take Profit reached at 3662.206 (+24.2 pips) |  | Consider moving SL to break even 🔒 |  | 🔑 Ref: 1797268860000S",
    ),
    (
        3371,
        "tp2",
        "1797268860000S",
        "3659.788",
        "✅ TP2 HIT — XAUUSD |  | Take Profit reached at 3659.788 (+48.4 pips) |  | Runner continues toward TP3 🏃 |  | 🔑 Ref: 1797268860000S",
    ),
    (
        3372,
        "signal",
        "1797273900000B",
        ("3669.650", "3666.295", "3672.166", "3674.683", "3679.715"),
        "🎯 SIGNAL ALERT | BUY LIMIT — XAUUSD |  | 📊 Timeframe: 3 |  | 💰 Entry: 3669.650 | 🛑 SL: 3666.295 (33.6 pips) |  | ✅ TP1: 3672.166 (25.2 pips, 0.75R) | ✅ TP2: 3674.683 (50.3 pips, 1.5R) | ✅ TP3: 3679.715 (100.7 pips, 3R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1797273900000B",
    ),
    (
        3373,
        "fill",
        "1797273900000B",
        "3669.650",
        "✅ ZONE ACTIVE — XAUUSD BUY |  | Filled at 3669.650. Tracking has started. |  | 🔑 Ref: 1797273900000B",
    ),
    (
        3374,
        "sl",
        "1797273900000B",
        "3666.295",
        "🛑 SL HIT — XAUUSD |  | Stop Loss reached at 3666.295 (-33.6 pips) |  | Trade closed — on to the next 🔁 |  | 🔑 Ref: 1797273900000B",
    ),
]

# Real rows of the same CSV that are not engine alerts (old SamG layouts, chat, wrap-up).
NOT_ALERTS = [
    "🎯 SIGNAL ALERT |  | 📊 XAUUSD · 3 | 📈 Direction: SELL |  | 💰 Entry: 4268.520 | 🛑 SL: 4273.945 (54.2 pips) |  | ✅ TP1: 4263.095 (54.2 pips, 1R) | ✅ TP2: 4254.958 (135.6 pips, 2.5R) | ✅ TP3: 4241.395 (271.2 pips, 5R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1790240760000S",
    "🎯 LIMIT ORDER SIGNAL |  | 📊 XAUUSD · 3 | 📈 Direction: BUY LIMIT |  | 💰 Entry: 3652.290 | 🛑 SL: 3649.490 (28 pips) |  | ✅ TP1: 3654.390 (21 pips, 0.75R) | ✅ TP2: 3656.490 (42 pips, 1.5R) | ✅ TP3: 3661.365 (90.7 pips, 3.24R) |  | Trade responsibly! 📈 |  | 🔑 Ref: 1796123520000B",
    "Thats all the trades for the week team! What an insane week this has been 📈",
    "",
]


def csv_text(raw):
    return raw.replace(" | ", "\n")


def spans(text, entities, kind):
    raw = text.encode("utf-16-le")
    return [
        raw[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le")
        for e in entities
        if isinstance(e, kind)
    ]


BRAND = "\n\n⭐ t.me/SolidusEngine"


class FakeRegistry:
    """Saved Messages registry stand-in: custom emoji for the aliases it knows, None otherwise."""

    def __init__(self, known):
        self.known = dict(known)  # alias -> (fallback text, document id)

    def get(self, alias):
        return {"type": "custom"} if alias in self.known else None

    def render(self, template):
        alias = template[1:-1]
        if alias not in self.known:
            return template, []
        text, doc = self.known[alias]
        return text, [MessageEntityCustomEmoji(offset=0, length=fmt._utf16_len(text), document_id=doc)]


class BrokenRegistry:
    def get(self, alias):
        raise RuntimeError("registry down")

    def render(self, template):
        raise RuntimeError("registry down")


def no_env():
    return mock.patch.dict(
        os.environ, {k: v for k, v in os.environ.items() if not k.startswith("SOLIDUS_EMOJI_")}, clear=True
    )


class ParseTests(unittest.TestCase):
    def test_pine_signal(self):
        sig = fmt.parse_alert(PINE["signal"])
        self.assertEqual(
            sig,
            Signal(
                ref=REF,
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
            ),
        )

    def test_pine_updates(self):
        expected = {
            "fill": Update(REF, "fill", 3664.55, None),
            "tp1": Update(REF, "tp1", 3661.64, 29.1),
            "tp2": Update(REF, "tp2", 3658.73, 58.2),
            "tp3": Update(REF, "tp3", 3652.91, 116.4),
            "sl": Update(REF, "sl", 3668.43, -38.8),
            "cancel": Update(REF, "cancel", 3664.55, None),
        }
        for kind, upd in expected.items():
            self.assertEqual(fmt.parse_alert(PINE[kind]), upd, kind)

    def test_csv_rows_every_kind(self):
        kinds = set()
        for msg_id, kind, ref, prices, raw in CSV_ROWS:
            got = fmt.parse_alert(csv_text(raw))
            self.assertIsNotNone(got, msg_id)
            self.assertEqual(got.ref, ref, msg_id)
            if kind == "signal":
                self.assertIsInstance(got, Signal, msg_id)
                values = (got.entry, got.sl, got.tp1, got.tp2, got.tp3)
                self.assertEqual(tuple(f"{v:.3f}" for v in values), prices, msg_id)
                self.assertEqual(got.side, "BUY" if ref.endswith("B") else "SELL", msg_id)
                rrs = tuple(float(x) for x in re.findall(r"([\d.]+)R\)", raw))
                self.assertEqual(got.tp_rr, rrs, msg_id)
            else:
                self.assertIsInstance(got, Update, msg_id)
                self.assertEqual(got.kind, kind, msg_id)
                self.assertEqual(f"{got.price:.3f}", prices, msg_id)
                if kind == "sl":
                    self.assertLess(got.pips, 0, msg_id)
                elif kind.startswith("tp"):
                    self.assertGreater(got.pips, 0, msg_id)
                else:
                    self.assertIsNone(got.pips, msg_id)
            kinds.add(kind)
        self.assertEqual(kinds, {"signal", "fill", "tp1", "tp2", "tp3", "sl", "cancel"})
        self.assertEqual(len(CSV_ROWS), 20)

    def test_trailing_spaces_are_tolerated(self):
        for kind, text in PINE.items():
            padded = "\n".join(line + "  " for line in text.split("\n")) + " \n"
            self.assertEqual(fmt.parse_alert(padded), fmt.parse_alert(text), kind)
        for _, _, _, _, raw in CSV_ROWS:  # the CSV rows keep a trailing space on blank lines
            self.assertIsNotNone(fmt.parse_alert(raw.replace(" | ", " \n")))

    def test_unknown_texts_are_none(self):
        for raw in NOT_ALERTS:
            self.assertIsNone(fmt.parse_alert(csv_text(raw)), raw[:40])
        self.assertIsNone(fmt.parse_alert(None))
        self.assertIsNone(fmt.parse_alert("Good morning team 🔥"))

    def test_missing_or_invalid_ref_is_none(self):
        for kind, text in PINE.items():
            head, _ = text.rsplit("🔑", 1)
            self.assertIsNone(fmt.parse_alert(head.rstrip()), kind)  # no Ref
            self.assertIsNone(fmt.parse_alert(head + "🔑 Ref: 179728326000S"), kind)  # 12 digits
            self.assertIsNone(fmt.parse_alert(head + "🔑 Ref: 1797283260000X"), kind)  # bad suffix
            self.assertIsNone(fmt.parse_alert(text + "\n\n🔑 Ref: 1797283260001S"), kind)  # two refs
        # the side in the text must agree with the Ref suffix
        self.assertIsNone(fmt.parse_alert(PINE["signal"].replace(REF, "1797283260000B")))
        self.assertIsNone(fmt.parse_alert(PINE["fill"].replace(REF, "1797283260000B")))
        self.assertIsNone(fmt.parse_alert(PINE["cancel"].replace(REF, "1797283260000B")))

    def test_market_and_formatted_posts_are_not_alerts(self):
        self.assertIsNone(fmt.parse_alert(PINE["signal"].replace("SELL LIMIT", "SELL MARKET")))
        with no_env():
            sig = fmt.parse_alert(PINE["signal"])
            self.assertIsNone(fmt.parse_alert(fmt.format_signal(sig).text))
            self.assertIsNone(fmt.parse_alert(fmt.format_update(fmt.parse_alert(PINE["tp1"]), sig).text))

    def test_prices_round_trip_to_three_decimals(self):
        for msg_id, kind, _, prices, raw in CSV_ROWS:
            got = fmt.parse_alert(csv_text(raw))
            with no_env():
                out = fmt.format_signal(got) if kind == "signal" else None
            if out is not None:
                self.assertEqual(
                    spans(out.text, out.entities, MessageEntityCode), [prices[0], *prices[2:], prices[1]]
                )
        for text in ("3664.550", "3659.788", "3700.000", "3661.6", "4000"):
            sig2 = fmt.parse_alert(PINE["signal"].replace("3664.550", text))
            self.assertEqual(f"{sig2.entry:.3f}", f"{float(text):.3f}")


class FormatTests(unittest.TestCase):
    def setUp(self):
        self.env = no_env()
        self.env.start()
        self.addCleanup(self.env.stop)
        self.sig = fmt.parse_alert(PINE["signal"])

    def test_signal_exact_text_and_entities(self):
        out = fmt.format_signal(self.sig)
        self.assertIsInstance(out, Formatted)
        self.assertEqual((out.kind, out.signal, out.update), ("signal", self.sig, None))
        self.assertEqual(
            out.text,
            "🚨 XAUUSD SELL LIMIT\n\n"
            "➡️ ENTRY = 3664.550\n\n"
            "✅ TP1 = 3661.640 (+0.75 RR)\n"
            "✅ TP2 = 3658.730 (+1.5 RR)\n"
            "✅ TP3 = 3652.910 (+3.0 RR)\n\n"
            "❌ SL = 3668.430 (-1.0 RR)\n\n"
            "⚠️ NOT FINANCIAL ADVICE\n"
            "⭐ t.me/SolidusEngine",
        )
        self.assertEqual(
            spans(out.text, out.entities, MessageEntityBold),
            [
                "XAUUSD SELL LIMIT",
                "ENTRY",
                "TP1",
                "TP2",
                "TP3",
                "SL",
                "NOT FINANCIAL ADVICE",
                "t.me/SolidusEngine",
            ],
        )
        self.assertEqual(
            spans(out.text, out.entities, MessageEntityCode),
            ["3664.550", "3661.640", "3658.730", "3652.910", "3668.430"],
        )
        self.assertEqual(spans(out.text, out.entities, MessageEntityItalic), [])
        offsets = [e.offset for e in out.entities]
        self.assertEqual(offsets, sorted(offsets))

    def test_buy_signal(self):
        buy = fmt.parse_alert(csv_text(CSV_ROWS[1][4]))
        out = fmt.format_signal(buy)
        self.assertTrue(out.text.startswith("🚨 XAUUSD BUY LIMIT\n\n➡️ ENTRY = "))
        self.assertIn("✅ TP3 = 3708.590 (+5.85 RR)", out.text)

    def test_each_update_exact(self):
        cases = {
            "fill": ("🔴 ZONE TRIGGERED/ACTIVATED\nOrder filled · trade is live", []),
            "tp1": (
                "✅ TP1 HIT — +29.1 PIPS (+0.75 RR)\nSecure partials · consider SL to breakeven",
                ["+29.1 PIPS"],
            ),
            "tp2": ("✅ TP2 HIT — +58.2 PIPS (+1.5 RR)\nRunner continues toward TP3", ["+58.2 PIPS"]),
            "tp3": (
                "🏆 TP3 HIT — +116.4 PIPS (+3.0 RR)\nFinal target reached · trade closed",
                ["+116.4 PIPS"],
            ),
            "sl": ("❌ SL HIT — -38.8 PIPS (-1.0 RR)\nTrade closed · on to the next", ["-38.8 PIPS"]),
            "cancel": ("⛔️ TRADE CANCELLED\nSetup no longer valid", []),
        }
        heads = {
            "fill": "ZONE TRIGGERED/ACTIVATED",
            "tp1": "TP1 HIT",
            "tp2": "TP2 HIT",
            "tp3": "TP3 HIT",
            "sl": "SL HIT",
            "cancel": "TRADE CANCELLED",
        }
        for kind, (text, code) in cases.items():
            upd = fmt.parse_alert(PINE[kind])
            out = fmt.format_update(upd, self.sig)
            self.assertEqual((out.kind, out.update, out.signal), ("update", upd, self.sig), kind)
            self.assertEqual(out.text, text + BRAND, kind)
            self.assertEqual(
                spans(out.text, out.entities, MessageEntityBold), [heads[kind], "t.me/SolidusEngine"], kind
            )
            self.assertEqual(spans(out.text, out.entities, MessageEntityCode), code, kind)
            self.assertEqual(spans(out.text, out.entities, MessageEntityItalic), [text.split("\n")[1]], kind)

    def test_update_rr_omitted_without_parent(self):
        self.assertEqual(
            fmt.format_update(fmt.parse_alert(PINE["tp2"])).text,
            "✅ TP2 HIT — +58.2 PIPS\nRunner continues toward TP3" + BRAND,
        )
        self.assertEqual(
            fmt.format_update(fmt.parse_alert(PINE["sl"]), None).text,
            "❌ SL HIT — -38.8 PIPS\nTrade closed · on to the next" + BRAND,
        )
        other = Signal(**{**self.sig.__dict__, "ref": "1797283260001S"})
        self.assertNotIn("RR", fmt.format_update(fmt.parse_alert(PINE["tp1"]), other).text)

    def test_tp3_rr_comes_from_the_parent(self):
        parent = fmt.parse_alert(csv_text(CSV_ROWS[11][4]))  # TP3 11.61R
        upd = Update(parent.ref, "tp3", parent.tp3, 167.2)
        self.assertEqual(
            fmt.format_update(upd, parent).text.split("\n")[0], "🏆 TP3 HIT — +167.2 PIPS (+11.61 RR)"
        )
        out = fmt.format_update(Update(REF, "tp2", 3658.73, 58.0), self.sig)  # whole pips print like Pine
        self.assertEqual(spans(out.text, out.entities, MessageEntityCode), ["+58 PIPS"])

    def test_every_emoji_is_animated_custom_and_offsets_are_exact(self):
        registry = FakeRegistry({"RedLightning": ("⚡", 11), "RedCross": ("\U0001f6ab", 12)})
        out = fmt.format_signal(self.sig, registry=registry)  # the worker's own registry is not used
        found = [e for e in out.entities if isinstance(e, MessageEntityCustomEmoji)]
        slots = ["SIGNAL", "ENTRY", "TICK", "TICK", "TICK", "STOP", "NOTE", "BRAND"]
        self.assertEqual([e.document_id for e in found], [emoji.SLOTS[s][1] for s in slots])
        self.assertEqual(
            spans(out.text, out.entities, MessageEntityCustomEmoji), [emoji.SLOTS[s][0] for s in slots]
        )
        # surrogate pairs before them: Python indexes and UTF-16 offsets differ, spans must still be exact
        code = [e for e in out.entities if isinstance(e, MessageEntityCode)]
        self.assertNotEqual(code[-1].offset, out.text.index("3668.430"))
        self.assertEqual(spans(out.text, out.entities, MessageEntityCode)[-1], "3668.430")

    def test_env_id_swaps_one_slot_and_junk_is_ignored(self):
        with mock.patch.dict(os.environ, {"SOLIDUS_EMOJI_TICK": "555", "SOLIDUS_EMOJI_NOTE": "abc"}):
            out = fmt.format_signal(self.sig)
        ids = [e.document_id for e in out.entities if isinstance(e, MessageEntityCustomEmoji)]
        self.assertEqual(ids.count(555), 3)
        self.assertIn(emoji.SLOTS["NOTE"][1], ids)

    def test_removed_lines_never_come_back(self):
        texts = [fmt.format_signal(self.sig).text]
        texts += [fmt.format_update(fmt.parse_alert(PINE[k]), self.sig).text for k in ("fill", "tp1", "sl")]
        for text in texts:
            for gone in ("Engine history", "Pending", "Solidus Signal Engine", "3m"):
                self.assertNotIn(gone, text)
            self.assertTrue(text.endswith("⭐ t.me/SolidusEngine"))

    def test_broken_registry_never_raises(self):
        out = fmt.format_signal(self.sig, registry=BrokenRegistry())
        self.assertTrue(out.text.startswith("🚨 XAUUSD SELL LIMIT"))

    def test_junk_update_never_raises(self):
        out = fmt.format_update(Update(REF, "weird"), None)
        self.assertEqual(out.kind, "update")
        self.assertIn(REF, out.text)


class CloseTests(unittest.TestCase):
    """The engine's optional close message (input tgClose in solidus_signal_engine.pine)."""

    TEXT = "⏹ TRADE CLOSED — XAUUSD\n\nRemaining position stopped at 3668.430 after TP2.\n\n🔑 Ref: " + REF

    def test_parse_close(self):
        self.assertEqual(fmt.parse_alert(self.TEXT), Update(ref=REF, kind="close", price=3668.43))
        self.assertEqual(fmt.parse_alert(self.TEXT.replace("⏹", "⏹️")), Update(REF, "close", 3668.43))
        self.assertEqual(fmt.close_after_tp(self.TEXT), 2)
        self.assertIsNone(fmt.close_after_tp(PINE["sl"]))
        self.assertIsNone(fmt.parse_alert(self.TEXT.replace("after TP2", "after TP3")))
        self.assertIsNone(fmt.parse_alert(self.TEXT.replace(REF, "123")))

    def test_format_close_names_the_target(self):
        upd = fmt.parse_alert(self.TEXT)
        out = fmt.format_update(upd, None, after_tp=2)
        self.assertEqual(out.text, "⛔️ TRADE CLOSED\nStopped after TP2 · result stays TP2" + BRAND)
        bold = [e for e in out.entities if isinstance(e, MessageEntityBold)]
        italic = [e for e in out.entities if isinstance(e, MessageEntityItalic)]
        self.assertEqual([utf16(out.text, e) for e in bold], ["TRADE CLOSED", "t.me/SolidusEngine"])
        self.assertEqual([utf16(out.text, e) for e in italic], ["Stopped after TP2 · result stays TP2"])

    def test_format_close_without_the_target(self):
        out = fmt.format_update(Update(REF, "close", 3668.43))
        self.assertTrue(out.text.startswith("⛔️ TRADE CLOSED\n"))
        self.assertNotIn("TP", out.text.split("\n")[1])


def utf16(text, entity):
    raw = text.encode("utf-16-le")
    return raw[entity.offset * 2 : (entity.offset + entity.length) * 2].decode("utf-16-le")


if __name__ == "__main__":
    unittest.main()
