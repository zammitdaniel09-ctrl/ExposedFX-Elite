"""Solidus end to end: one real December day of engine alerts replayed through the real package.

Real modules: formatter, ledger, sender, relay, schedule, eod, desk, news (with its fixture) and the
chart when matplotlib and Pillow are installed. Only the Telegram client and the candle source are fakes,
plus the Forex Factory download (the fixture week, moved back 7 days onto the replay day). No network.

The day is 2026-12-09 from samg-replica/data/messages.csv (51 alerts, in order, embedded below; the CSV
joins lines with " | ", turned back into newlines here). It has every kind of alert, an update for a
signal from the day before (unknown Ref), a degenerate signal (stop = entry), TP2 arriving before TP1,
and several cancel-then-new-signal pairs one minute apart.

Set SOLIDUS_E2E_PREVIEW_DIR to a folder to save every post the replay produced (text and PNG).
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import importlib.util
import io
import json
import logging
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
if not getattr(package, "__path__", None):
    package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import tv_candles  # noqa: E402
from telegram_worker.solidus import desk, eod, news, relay, schedule, sender, theme  # noqa: E402
from telegram_worker.solidus import main as solidus_main  # noqa: E402
from telegram_worker.solidus.ledger import Ledger  # noqa: E402

# CI installs neither matplotlib nor Pillow: signals then go out as text and the image checks are skipped.
HAVE_IMAGES = all(importlib.util.find_spec(name) is not None for name in ("matplotlib", "PIL"))

LOG = logging.getLogger("solidus-e2e")
DEST = -1005611057340
SOURCE = -1009990001111
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
DAY_DATE = dt.date(2026, 12, 9)  # a Wednesday
FIXTURE = ROOT / "tests" / "fixtures" / "solidus_ff_calendar.json"
FIXTURE_SHIFT = dt.timedelta(days=-7)  # the fixture is the week of 13 Dec; Wed 16 Dec -> Wed 9 Dec
ARRIVAL_DELAY = 3.0  # seconds between the alert's time and the worker seeing it (live, never stale)
REPLAY_ID_OFFSET = 100_000  # the webhook bot sending the whole day again under new intake ids
CATCHUP_ID_OFFSET = 200_000


DAY: tuple[tuple[int, str, str, str, str], ...] = (
    (
        3152,
        "2026-12-09T00:09:03Z",
        "signal",
        "1796774760000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3752.620\n🛑 SL: 3752.620 (0 pips)\n\n✅ TP1: 3752.620 (0 pips, 0.75R)\n✅ TP2: 3752.620 (0 pips, 1.5R)\n✅ TP3: 3756.845 (42.2 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796774760000B",
    ),
    (
        3153,
        "2026-12-09T00:15:07Z",
        "sl",
        "1796771700000S",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3760.355 (-55.7 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796771700000S",
    ),
    (
        3154,
        "2026-12-09T00:57:05Z",
        "cancel",
        "1796774760000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3752.620 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796774760000B",
    ),
    (
        3155,
        "2026-12-09T00:58:02Z",
        "signal",
        "1796777640000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3755.640\n🛑 SL: 3753.100 (25.4 pips)\n\n✅ TP1: 3757.545 (19.1 pips, 0.75R)\n✅ TP2: 3759.450 (38.1 pips, 1.5R)\n✅ TP3: 3772.395 (167.6 pips, 6.6R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796777640000B",
    ),
    (
        3156,
        "2026-12-09T01:09:02Z",
        "fill",
        "1796777640000B",
        "✅ ZONE ACTIVE — XAUUSD BUY\n\nFilled at 3755.640. Tracking has started.\n\n🔑 Ref: 1796777640000B",
    ),
    (
        3157,
        "2026-12-09T01:12:02Z",
        "sl",
        "1796777640000B",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3753.100 (-25.4 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796777640000B",
    ),
    (
        3158,
        "2026-12-09T01:18:02Z",
        "signal",
        "1796778900000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3766.355\n🛑 SL: 3772.470 (61.1 pips)\n\n✅ TP1: 3761.769 (45.9 pips, 0.75R)\n✅ TP2: 3757.183 (91.7 pips, 1.5R)\n✅ TP3: 3744.105 (222.5 pips, 3.64R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796778900000S",
    ),
    (
        3159,
        "2026-12-09T02:48:03Z",
        "cancel",
        "1796778900000S",
        "🚫 CANCELLED — XAUUSD SELL\n\nLevel 3766.355 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796778900000S",
    ),
    (
        3160,
        "2026-12-09T02:49:03Z",
        "signal",
        "1796784300000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3745.130\n🛑 SL: 3751.970 (68.4 pips)\n\n✅ TP1: 3740.000 (51.3 pips, 0.75R)\n✅ TP2: 3734.870 (102.6 pips, 1.5R)\n✅ TP3: 3724.610 (205.2 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796784300000S",
    ),
    (
        3161,
        "2026-12-09T02:51:01Z",
        "fill",
        "1796784300000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3745.130. Tracking has started.\n\n🔑 Ref: 1796784300000S",
    ),
    (
        3162,
        "2026-12-09T02:57:02Z",
        "sl",
        "1796784300000S",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3751.970 (-68.4 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796784300000S",
    ),
    (
        3163,
        "2026-12-09T03:24:01Z",
        "signal",
        "1796786460000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3745.880\n🛑 SL: 3736.670 (92.1 pips)\n\n✅ TP1: 3752.788 (69.1 pips, 0.75R)\n✅ TP2: 3759.695 (138.2 pips, 1.5R)\n✅ TP3: 3775.150 (292.7 pips, 3.18R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796786460000B",
    ),
    (
        3164,
        "2026-12-09T04:27:02Z",
        "cancel",
        "1796786460000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3745.880 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796786460000B",
    ),
    (
        3165,
        "2026-12-09T04:28:02Z",
        "signal",
        "1796790240000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3766.405\n🛑 SL: 3760.800 (56.1 pips)\n\n✅ TP1: 3770.609 (42 pips, 0.75R)\n✅ TP2: 3774.813 (84.1 pips, 1.5R)\n✅ TP3: 3784.525 (181.2 pips, 3.23R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796790240000B",
    ),
    (
        3166,
        "2026-12-09T05:21:05Z",
        "fill",
        "1796790240000B",
        "✅ ZONE ACTIVE — XAUUSD BUY\n\nFilled at 3766.405. Tracking has started.\n\n🔑 Ref: 1796790240000B",
    ),
    (
        3167,
        "2026-12-09T05:36:04Z",
        "tp1",
        "1796790240000B",
        "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3770.609 (+42 pips)\n\nConsider moving SL to break even 🔒\n\n🔑 Ref: 1796790240000B",
    ),
    (
        3168,
        "2026-12-09T06:21:04Z",
        "signal",
        "1796797080000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3764.025\n🛑 SL: 3774.150 (101.3 pips)\n\n✅ TP1: 3756.431 (75.9 pips, 0.75R)\n✅ TP2: 3748.838 (151.9 pips, 1.5R)\n✅ TP3: 3733.650 (303.8 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796797080000S",
    ),
    (
        3169,
        "2026-12-09T07:39:02Z",
        "fill",
        "1796797080000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3764.025. Tracking has started.\n\n🔑 Ref: 1796797080000S",
    ),
    (
        3170,
        "2026-12-09T07:57:05Z",
        "sl",
        "1796797080000S",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3774.150 (-101.3 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796797080000S",
    ),
    (
        3171,
        "2026-12-09T08:00:23Z",
        "signal",
        "1796803020000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3752.655\n🛑 SL: 3750.005 (26.5 pips)\n\n✅ TP1: 3754.643 (19.9 pips, 0.75R)\n✅ TP2: 3756.630 (39.8 pips, 1.5R)\n✅ TP3: 3774.375 (217.2 pips, 8.2R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796803020000B",
    ),
    (
        3172,
        "2026-12-09T09:27:03Z",
        "cancel",
        "1796803020000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3752.655 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796803020000B",
    ),
    (
        3173,
        "2026-12-09T09:28:03Z",
        "signal",
        "1796808240000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3758.150\n🛑 SL: 3757.045 (11.1 pips)\n\n✅ TP1: 3758.979 (8.3 pips, 0.75R)\n✅ TP2: 3759.808 (16.6 pips, 1.5R)\n✅ TP3: 3783.750 (256 pips, 23.17R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796808240000B",
    ),
    (
        3174,
        "2026-12-09T10:39:03Z",
        "cancel",
        "1796808240000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3758.150 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796808240000B",
    ),
    (
        3175,
        "2026-12-09T10:40:01Z",
        "signal",
        "1796812560000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3782.735\n🛑 SL: 3784.530 (18 pips)\n\n✅ TP1: 3781.389 (13.5 pips, 0.75R)\n✅ TP2: 3780.043 (26.9 pips, 1.5R)\n✅ TP3: 3773.400 (93.4 pips, 5.2R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796812560000S",
    ),
    (
        3176,
        "2026-12-09T10:48:06Z",
        "fill",
        "1796812560000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3782.735. Tracking has started.\n\n🔑 Ref: 1796812560000S",
    ),
    (
        3177,
        "2026-12-09T10:51:01Z",
        "sl",
        "1796812560000S",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3784.530 (-18 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796812560000S",
    ),
    (
        3178,
        "2026-12-09T12:33:04Z",
        "signal",
        "1796819400000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3776.550\n🛑 SL: 3779.025 (24.7 pips)\n\n✅ TP1: 3774.694 (18.6 pips, 0.75R)\n✅ TP2: 3772.838 (37.1 pips, 1.5R)\n✅ TP3: 3769.125 (74.2 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796819400000S",
    ),
    (
        3179,
        "2026-12-09T12:36:01Z",
        "fill",
        "1796819400000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3776.550. Tracking has started.\n\n🔑 Ref: 1796819400000S",
    ),
    (
        3180,
        "2026-12-09T12:39:06Z",
        "tp1",
        "1796819400000S",
        "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3774.694 (+18.6 pips)\n\nConsider moving SL to break even 🔒\n\n🔑 Ref: 1796819400000S",
    ),
    (
        3181,
        "2026-12-09T13:42:08Z",
        "signal",
        "1796823540000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3775.180\n🛑 SL: 3770.245 (49.3 pips)\n\n✅ TP1: 3778.881 (37 pips, 0.75R)\n✅ TP2: 3782.582 (74 pips, 1.5R)\n✅ TP3: 3789.985 (148 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796823540000B",
    ),
    (
        3182,
        "2026-12-09T14:57:02Z",
        "cancel",
        "1796823540000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3775.180 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796823540000B",
    ),
    (
        3183,
        "2026-12-09T14:58:04Z",
        "signal",
        "1796828040000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3781.825\n🛑 SL: 3778.095 (37.3 pips)\n\n✅ TP1: 3784.623 (28 pips, 0.75R)\n✅ TP2: 3787.420 (56 pips, 1.5R)\n✅ TP3: 3796.795 (149.7 pips, 4.01R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796828040000B",
    ),
    (
        3184,
        "2026-12-09T15:24:01Z",
        "cancel",
        "1796828040000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3781.825 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796828040000B",
    ),
    (
        3185,
        "2026-12-09T15:25:03Z",
        "signal",
        "1796829660000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3793.135\n🛑 SL: 3791.175 (19.6 pips)\n\n✅ TP1: 3794.605 (14.7 pips, 0.75R)\n✅ TP2: 3796.075 (29.4 pips, 1.5R)\n✅ TP3: 3816.855 (237.2 pips, 12.1R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796829660000B",
    ),
    (
        3186,
        "2026-12-09T15:39:02Z",
        "fill",
        "1796829660000B",
        "✅ ZONE ACTIVE — XAUUSD BUY\n\nFilled at 3793.135. Tracking has started.\n\n🔑 Ref: 1796829660000B",
    ),
    (
        3187,
        "2026-12-09T15:42:04Z",
        "sl",
        "1796829660000B",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3791.175 (-19.6 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796829660000B",
    ),
    (
        3188,
        "2026-12-09T15:54:14Z",
        "signal",
        "1796831460000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3804.005\n🛑 SL: 3816.855 (128.5 pips)\n\n✅ TP1: 3794.368 (96.4 pips, 0.75R)\n✅ TP2: 3784.730 (192.7 pips, 1.5R)\n✅ TP3: 3765.455 (385.5 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796831460000S",
    ),
    (
        3189,
        "2026-12-09T16:24:06Z",
        "cancel",
        "1796831460000S",
        "🚫 CANCELLED — XAUUSD SELL\n\nLevel 3804.005 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796831460000S",
    ),
    (
        3190,
        "2026-12-09T16:25:05Z",
        "signal",
        "1796833260000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3796.140\n🛑 SL: 3800.490 (43.5 pips)\n\n✅ TP1: 3792.878 (32.6 pips, 0.75R)\n✅ TP2: 3789.615 (65.3 pips, 1.5R)\n✅ TP3: 3781.165 (149.7 pips, 3.44R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796833260000S",
    ),
    (
        3191,
        "2026-12-09T18:30:10Z",
        "cancel",
        "1796833260000S",
        "🚫 CANCELLED — XAUUSD SELL\n\nLevel 3796.140 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796833260000S",
    ),
    (
        3192,
        "2026-12-09T18:31:03Z",
        "signal",
        "1796840820000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3783.515\n🛑 SL: 3787.005 (34.9 pips)\n\n✅ TP1: 3780.897 (26.2 pips, 0.75R)\n✅ TP2: 3778.280 (52.4 pips, 1.5R)\n✅ TP3: 3773.045 (104.7 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796840820000S",
    ),
    (
        3193,
        "2026-12-09T19:00:20Z",
        "fill",
        "1796840820000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3783.515. Tracking has started.\n\n🔑 Ref: 1796840820000S",
    ),
    (
        3194,
        "2026-12-09T19:03:03Z",
        "tp2",
        "1796840820000S",
        "✅ TP2 HIT — XAUUSD\n\nTake Profit reached at 3778.280 (+52.4 pips)\n\nRunner continues toward TP3 🏃\n\n🔑 Ref: 1796840820000S",
    ),
    (
        3195,
        "2026-12-09T19:03:04Z",
        "tp1",
        "1796840820000S",
        "✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3780.897 (+26.2 pips)\n\nConsider moving SL to break even 🔒\n\n🔑 Ref: 1796840820000S",
    ),
    (
        3196,
        "2026-12-09T19:03:04Z",
        "tp3",
        "1796840820000S",
        "✅ TP3 HIT — XAUUSD\n\nFinal target reached at 3773.045 (+104.7 pips)\n\nTrade complete — all targets achieved 🎉\n\n🔑 Ref: 1796840820000S",
    ),
    (
        3197,
        "2026-12-09T19:21:04Z",
        "signal",
        "1796843880000S",
        "🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3759.570\n🛑 SL: 3786.695 (271.3 pips)\n\n✅ TP1: 3739.226 (203.4 pips, 0.75R)\n✅ TP2: 3718.883 (406.9 pips, 1.5R)\n✅ TP3: 3678.195 (813.8 pips, 3R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796843880000S",
    ),
    (
        3198,
        "2026-12-09T19:39:04Z",
        "fill",
        "1796843880000S",
        "✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3759.570. Tracking has started.\n\n🔑 Ref: 1796843880000S",
    ),
    (
        3199,
        "2026-12-09T19:57:08Z",
        "sl",
        "1796843880000S",
        "🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3786.695 (-271.3 pips)\n\nTrade closed — on to the next 🔁\n\n🔑 Ref: 1796843880000S",
    ),
    (
        3200,
        "2026-12-09T20:09:03Z",
        "signal",
        "1796846760000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3733.635\n🛑 SL: 3717.665 (159.7 pips)\n\n✅ TP1: 3745.613 (119.8 pips, 0.75R)\n✅ TP2: 3757.590 (239.6 pips, 1.5R)\n✅ TP3: 3806.280 (726.4 pips, 4.55R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796846760000B",
    ),
    (
        3201,
        "2026-12-09T21:06:02Z",
        "cancel",
        "1796846760000B",
        "🚫 CANCELLED — XAUUSD BUY\n\nLevel 3733.635 is no longer valid — a new range has formed.\n\n🔑 Ref: 1796846760000B",
    ),
    (
        3202,
        "2026-12-09T21:07:01Z",
        "signal",
        "1796850180000B",
        "🎯 SIGNAL ALERT\nBUY LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3755.220\n🛑 SL: 3742.345 (128.8 pips)\n\n✅ TP1: 3764.876 (96.6 pips, 0.75R)\n✅ TP2: 3774.532 (193.1 pips, 1.5R)\n✅ TP3: 3854.375 (991.6 pips, 7.7R)\n\nTrade responsibly! 📈\n\n🔑 Ref: 1796850180000B",
    ),
)

# What the messages say, worked out by hand from DAY with the spec's result convention (furthest target
# reached, else -1R at the stop; cancelled and unfilled signals have no result). Ref -> (state, pips, R).
EXPECTED: dict[str, tuple[str, Optional[float], Optional[float]]] = {
    "1796774760000B": ("cancelled", None, None),
    "1796777640000B": ("stopped", -25.4, -1.0),
    "1796778900000S": ("cancelled", None, None),
    "1796784300000S": ("stopped", -68.4, -1.0),
    "1796786460000B": ("cancelled", None, None),
    "1796790240000B": ("tp1", 42.0, 0.75),
    "1796797080000S": ("stopped", -101.3, -1.0),
    "1796803020000B": ("cancelled", None, None),
    "1796808240000B": ("cancelled", None, None),
    "1796812560000S": ("stopped", -18.0, -1.0),
    "1796819400000S": ("tp1", 18.6, 0.75),
    "1796823540000B": ("cancelled", None, None),
    "1796828040000B": ("cancelled", None, None),
    "1796829660000B": ("stopped", -19.6, -1.0),
    "1796831460000S": ("cancelled", None, None),
    "1796833260000S": ("cancelled", None, None),
    "1796840820000S": ("tp3", 104.7, 3.0),
    "1796843880000S": ("stopped", -271.3, -1.0),
    "1796846760000B": ("cancelled", None, None),
    "1796850180000B": ("pending", None, None),
}
EXPECTED_NET_PIPS = -338.7  # -25.4 -68.4 +42 -101.3 -18 +18.6 -19.6 +104.7 -271.3
EXPECTED_NET_R = -1.5  # six stops at -1R, two TP1 at 0.75R, one TP3 at 3R
PREVIOUS_DAY_REF = "1796771700000S"  # message 3153: a stop for a signal from 8 Dec, not in this ledger
ZERO_STOP_REF = "1796774760000B"  # message 3152: SL = entry (0 pips), recorded and logged, never posted
ZERO_STOP_MID = 3152

# Scheduler ticks (UTC). In December London is UTC+0 and New York UTC-5.
TICKS = (
    dt.datetime(2026, 12, 9, 0, 0, 0, tzinfo=dt.timezone.utc),  # first tick: leaves the fresh state
    dt.datetime(2026, 12, 9, 7, 0, 20, tzinfo=dt.timezone.utc),  # news 07:00 London
    dt.datetime(2026, 12, 9, 8, 0, 10, tzinfo=dt.timezone.utc),  # London open, before the 08:00:23 alert
    dt.datetime(2026, 12, 9, 14, 30, 10, tzinfo=dt.timezone.utc),  # New York open 09:30 NY
    dt.datetime(2026, 12, 9, 22, 5, 10, tzinfo=dt.timezone.utc),  # end of day 22:05 UTC
    dt.datetime(2026, 12, 9, 22, 15, 10, tzinfo=dt.timezone.utc),  # week recap: Fridays only, not today
)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def at(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def entry_of(text: str) -> float:
    found = re.search(r"Entry:\s*(\d+(?:\.\d+)?)", text)
    assert found, text
    return float(found.group(1))


def side_of(ref: str) -> str:
    return "BUY" if ref.endswith("B") else "SELL"


def intake(mid: int, iso: str, text: str) -> SimpleNamespace:
    """An intake chat message as Telethon gives it (text only, no reply link)."""
    return SimpleNamespace(id=mid, message=text, raw_text=text, date=at(iso), reply_to=None)


@dataclass
class Sent:
    id: int
    chat: int
    kind: str  # "photo" or "text"
    text: str
    entities: list[Any]
    parse_mode: Any
    reply_to: Optional[int]
    png: Optional[bytes] = None
    file_name: Optional[str] = None
    label: str = ""


@dataclass
class FakeClient:
    """The Telethon calls the Solidus package makes, recorded; message ids count up from 1000."""

    sent: list[Sent] = field(default_factory=list)
    next_id: int = 1000
    handlers: list[tuple[Any, Any]] = field(default_factory=list)
    removed: list[Any] = field(default_factory=list)
    intake: list[Any] = field(default_factory=list)

    def _add(self, **kwargs: Any) -> SimpleNamespace:
        self.next_id += 1
        self.sent.append(Sent(id=self.next_id, **kwargs))
        return SimpleNamespace(id=self.next_id)

    async def send_message(
        self,
        chat: int,
        text: str,
        *,
        formatting_entities: Any = None,
        parse_mode: Any = "md",
        reply_to: Optional[int] = None,
        link_preview: bool = True,
    ) -> SimpleNamespace:
        return self._add(
            chat=chat,
            kind="text",
            text=text,
            entities=list(formatting_entities or []),
            parse_mode=parse_mode,
            reply_to=reply_to,
        )

    async def send_file(
        self,
        chat: int,
        file: Any,
        *,
        caption: Optional[str] = None,
        formatting_entities: Any = None,
        parse_mode: Any = "md",
        reply_to: Optional[int] = None,
    ) -> SimpleNamespace:
        data = file.getvalue() if isinstance(file, io.BytesIO) else bytes(file)
        return self._add(
            chat=chat,
            kind="photo",
            text=caption or "",
            entities=list(formatting_entities or []),
            parse_mode=parse_mode,
            reply_to=reply_to,
            png=data,
            file_name=getattr(file, "name", None),
        )

    # used by run_relay and the catch-up pass
    async def get_entity(self, chat: int) -> SimpleNamespace:
        return SimpleNamespace(id=chat, title="Solidus intake (fake)")

    async def get_messages(
        self, chat: int, limit: int = 1, min_id: int = 0, reverse: bool = False, **_: Any
    ) -> list[Any]:
        if chat != SOURCE:
            return []
        rows = sorted((m for m in self.intake if m.id > min_id), key=lambda m: m.id)
        if not reverse:
            rows = rows[::-1]
        return rows[:limit]

    def add_event_handler(self, callback: Any, event: Any = None) -> None:
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback: Any, event: Any = None) -> int:
        self.removed.append(callback)
        self.handlers = [(cb, ev) for cb, ev in self.handlers if cb is not callback]
        return 1


class FakeCandles:
    """Stands in for tv_candles.fetch_bars: closed candles that end near the next signal's entry."""

    def __init__(self) -> None:
        self.anchor = 3750.0
        self.side = "BUY"
        self.end = dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc).timestamp()
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def aim(self, entry: float, side: str, when: dt.datetime) -> None:
        self.anchor, self.side, self.end = entry, side, when.timestamp()

    async def fetch_bars(self, symbol: str, timeframes: Any = (), n: int = 300, **_: Any) -> dict[str, Any]:
        self.calls.append((symbol, tuple(timeframes)))
        return {str(tf): self.bars(int(tf), n) for tf in timeframes}

    def bars(self, tf: int, n: int) -> list[list[float]]:
        rng = random.Random(f"{self.anchor:.3f}-{tf}")
        scale = 0.9 * math.sqrt(tf)
        rows: list[list[float]] = []
        close = 0.0
        for _ in range(n):
            open_ = close
            close = open_ + rng.gauss(0, scale)
            high = max(open_, close) + abs(rng.gauss(0, scale / 2))
            low = min(open_, close) - abs(rng.gauss(0, scale / 2))
            rows.append([open_, high, low, close])
        # A limit waits for price to come back: below the entry for a SELL, above it for a BUY.
        target = self.anchor + (1.5 if self.side == "BUY" else -1.5)
        shift = target - rows[-1][3]
        start = self.end - (n + 1) * tf * 60
        return [
            [start + i * tf * 60, o + shift, h + shift, lo + shift, c + shift, 100.0]
            for i, (o, h, lo, c) in enumerate(rows)
        ]


def shifted_fixture() -> list[dict[str, Any]]:
    events = json.loads(FIXTURE.read_text(encoding="utf-8"))
    out = []
    for event in events:
        moved = dict(event)
        moved["date"] = (dt.datetime.fromisoformat(event["date"]) + FIXTURE_SHIFT).isoformat()
        out.append(moved)
    return out


def caption_number(text: str, label: str) -> str:
    found = re.search(rf"^{re.escape(label)} = (.+)$", text, re.MULTILINE)
    assert found, f"{label!r} missing from:\n{text}"
    return found.group(1).strip()


class Replay:
    """Runs the whole day once (it renders 20 charts), then three more replays of the same alerts."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.client = FakeClient()
        self.candles = FakeCandles()
        self.ledger = Ledger(tmp / "solidus_ledger.sqlite3")
        self.now = TICKS[0].timestamp()
        self.chart: Any = None
        if HAVE_IMAGES:
            from telegram_worker.solidus import chart

            self.chart = chart
        self.relay = relay.Relay(self.client, self.ledger, LOG, chart=self.chart, clock=lambda: self.now)
        self.scheduler = schedule.Scheduler(self.client, LOG, self.ledger, state_path=tmp / "schedule.json")
        self.outcomes: dict[int, str] = {}
        self.posts_by_msg: dict[int, list[Sent]] = {}
        self.posts_by_job: dict[str, list[Sent]] = {}
        self.actions: list[tuple[str, str, str]] = []  # (tick time, job, outcome)
        self.first_pass_count = 0
        self.replay_outcomes: dict[str, list[str]] = {}
        self.replay_sent: dict[str, int] = {}
        self.day_before: list[Any] = []
        self.day_after: list[Any] = []
        self.eod_complete: Any = None
        self.week_recap: Any = None

    async def run(self) -> None:
        timeline: list[tuple[float, int, Any]] = [(t.timestamp(), 0, t) for t in TICKS]
        timeline += [(at(row[1]).timestamp() + ARRIVAL_DELAY, 1, row) for row in DAY]
        for when, order, item in sorted(timeline, key=lambda e: (e[0], e[1])):
            self.now = when
            before = len(self.client.sent)
            if order == 0:
                for job, outcome in await self.scheduler.tick(item):
                    self.actions.append((item.strftime("%H:%M:%S"), job, outcome))
                    for post in self.client.sent[before:]:
                        post.label = job
                    self.posts_by_job.setdefault(job, []).extend(self.client.sent[before:])
                    before = len(self.client.sent)
                continue
            mid, iso, kind, ref, text = item
            if kind == "signal":
                self.candles.aim(entry_of(text), side_of(ref), at(iso))
            self.outcomes[mid] = await self.relay.handle(intake(mid, iso, text), "live")
            new = self.client.sent[before:]
            for post in new:
                post.label = f"{mid}_{kind}"
            self.posts_by_msg[mid] = new
        self.first_pass_count = len(self.client.sent)
        self.day_before = self.ledger.day(DAY_DATE)

        # 1) the same intake messages again (a restart re-reads them)
        await self.again("same_ids", [intake(m, iso, t) for m, iso, _, _, t in DAY], ARRIVAL_DELAY)
        # 2) the webhook bot posts the whole day a second time under new intake ids
        rows = [intake(m + REPLAY_ID_OFFSET, iso, t) for m, iso, _, _, t in DAY]
        await self.again("new_ids", rows, ARRIVAL_DELAY)
        # 3) the catch-up pass reads the intake chat late in the evening (every alert is old by then)
        self.client.intake = [intake(m + CATCHUP_ID_OFFSET, iso, t) for m, iso, _, _, t in DAY]
        catchup = relay.CatchUp(self.client, self.relay, SOURCE, self.tmp, LOG, clock=lambda: self.now)
        catchup.checkpoint = CATCHUP_ID_OFFSET
        self.now = dt.datetime(2026, 12, 9, 23, 0, tzinfo=dt.timezone.utc).timestamp()
        start = len(self.client.sent)
        for _ in range(5):
            await catchup.run_pass()
        self.replay_sent["catchup"] = len(self.client.sent) - start
        self.replay_outcomes["catchup_checkpoint"] = [str(catchup.checkpoint)]
        self.day_after = self.ledger.day(DAY_DATE)

        complete_at = dt.datetime(2026, 12, 10, 1, 0, tzinfo=dt.timezone.utc)
        self.eod_complete = await eod.build_eod(complete_at, self.ledger)
        self.week_recap = desk.build_week_recap(TICKS[-1], self.ledger)

    async def again(self, name: str, messages: list[Any], delay: float) -> None:
        start = len(self.client.sent)
        outcomes = []
        for message in messages:
            self.now = message.date.timestamp() + delay
            outcomes.append(await self.relay.handle(message, "live"))
        self.replay_outcomes[name] = outcomes
        self.replay_sent[name] = len(self.client.sent) - start

    def save_previews(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        lines = []
        extra = [("eod_complete", self.eod_complete), ("week_recap", self.week_recap)]
        for n, post in enumerate(self.client.sent[: self.first_pass_count], 1):
            stem = f"{n:02d}_{post.label}"
            reply = f" reply_to={post.reply_to}" if post.reply_to else ""
            lines.append(f"#{n} dest_msg={post.id} {post.kind}{reply} utf16={utf16_len(post.text)} [{stem}]")
            lines.append(post.text)
            lines.append("")
            if post.png:
                (folder / f"{stem}.png").write_bytes(post.png)
        for name, item in extra:
            if item is None:
                continue
            lines.append(f"# {name} (built after the replay, not sent) utf16={utf16_len(item.text)}")
            lines.append(item.text)
            lines.append("")
            if item.image_png:
                (folder / f"{name}.png").write_bytes(item.image_png)
        (folder / "posts.txt").write_text("\n".join(lines), encoding="utf-8")


class EndToEndDayTests(unittest.TestCase):
    replay: Replay

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SOLIDUS_")}
        env.update({"DATA_DIR": str(tmp), "SOLIDUS_SCHEDULE": "1"})
        cls.replay = Replay(tmp)
        fixture = shifted_fixture()

        def no_network() -> list[dict[str, Any]]:
            cls.downloads += 1
            return fixture

        cls.downloads = 0
        with patch.dict(os.environ, env, clear=True), patch.object(
            tv_candles, "fetch_bars", cls.replay.candles.fetch_bars
        ), patch.object(news, "_download", no_network):
            asyncio.run(cls.replay.run())
        preview = os.environ.get("SOLIDUS_E2E_PREVIEW_DIR", "").strip()
        if preview:
            cls.replay.save_previews(Path(preview))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.replay.ledger.close()
        cls._tmp.cleanup()

    # helpers
    def signal_rows(self) -> list[tuple[int, str, str, str, str]]:
        return [row for row in DAY if row[2] == "signal"]

    def posted_signal_rows(self) -> list[tuple[int, str, str, str, str]]:
        return [row for row in self.signal_rows() if row[3] != ZERO_STOP_REF]

    def signal_post(self, mid: int) -> Sent:
        posts = self.replay.posts_by_msg[mid]
        self.assertEqual(len(posts), 1, f"signal {mid} must be exactly one channel message: {posts}")
        return posts[0]

    def dest_of_ref(self, ref: str) -> int:
        mids = [row[0] for row in self.signal_rows() if row[3] == ref]
        self.assertEqual(len(mids), 1, ref)
        return self.signal_post(mids[0]).id

    # the day as embedded
    def test_embedded_day_is_the_real_mix(self) -> None:
        kinds = [row[2] for row in DAY]
        self.assertEqual(len(DAY), 51)
        self.assertEqual(kinds.count("signal"), 20)
        self.assertEqual(sorted({row[3] for row in self.signal_rows()}), sorted(EXPECTED))
        self.assertEqual([row[0] for row in DAY], sorted(row[0] for row in DAY), "messages are in order")
        self.assertTrue(all(row[1].startswith("2026-12-09") for row in DAY))

    # signals
    def test_every_signal_is_posted_once(self) -> None:
        for mid, _, _, ref, _ in self.posted_signal_rows():
            self.assertEqual(self.replay.outcomes[mid], relay.POSTED, f"signal {mid} {ref}")
            post = self.signal_post(mid)
            self.assertIsNone(post.reply_to, "a signal starts its own thread")
            self.assertEqual(self.replay.ledger.dest_msg_id(ref), post.id, "the ledger keeps the channel id")
            self.assertEqual(self.replay.ledger.signal_status(ref), "sent")
        refs = [p.text for p in self.replay.client.sent[: self.replay.first_pass_count]]
        self.assertEqual(
            len(refs), 19 + 29 + 4, "19 signals, 29 updates, news, two session notices, end of day"
        )

    def test_zero_stop_signal_is_recorded_not_posted(self) -> None:
        self.assertEqual(self.replay.outcomes[ZERO_STOP_MID], relay.HANDLED)
        self.assertEqual(self.replay.posts_by_msg[ZERO_STOP_MID], [])
        self.assertEqual(self.replay.ledger.signal_status(ZERO_STOP_REF), "not_posted")
        self.assertIsNone(self.replay.ledger.dest_msg_id(ZERO_STOP_REF))
        cancel_mid = next(r[0] for r in DAY if r[3] == ZERO_STOP_REF and r[2] == "cancel")
        self.assertEqual(self.replay.posts_by_msg[cancel_mid], [], "no reply under a signal never posted")
        rows = {r.signal.ref: r for r in self.replay.day_before}
        self.assertEqual(rows[ZERO_STOP_REF].state, "cancelled", "still counted in the day's numbers")

    @unittest.skipUnless(HAVE_IMAGES, "matplotlib and Pillow are needed for the chart photo")
    def test_every_signal_is_a_chart_photo_with_its_caption(self) -> None:
        from PIL import Image

        for mid, _, _, ref, text in self.posted_signal_rows():
            post = self.signal_post(mid)
            self.assertEqual(post.kind, "photo", f"signal {mid} {ref} went out without its chart")
            self.assertTrue(post.png and post.png.startswith(PNG_MAGIC))
            self.assertTrue(str(post.file_name).endswith(".png"), "the .png name makes Telethon send a photo")
            with Image.open(io.BytesIO(post.png)) as image:
                self.assertEqual(image.size, (2000, 1250))
            self.assertTrue(post.text, "the house text rides as the caption")
            self.assertIn(f"{entry_of(text):.3f}", post.text)
        self.assertGreaterEqual(len(self.replay.candles.calls), 19, "the chart asked the candle source")
        self.assertTrue(all(sym == "OANDA:XAUUSD" for sym, _ in self.replay.candles.calls))

    def test_signal_captions_fit_and_end_with_the_disclaimer(self) -> None:
        for mid, _, _, ref, _ in self.posted_signal_rows():
            post = self.signal_post(mid)
            self.assertLessEqual(utf16_len(post.text), sender.CAPTION_LIMIT, f"signal {ref}")
            self.assertIn(theme.DISCLAIMER, post.text.strip().splitlines()[-2], post.text)
            self.assertTrue(post.text.endswith("t.me/SolidusEngine"), post.text)
            self.assertIn(side_of(ref), post.text)

    def test_every_post_is_plain_text_with_valid_entities_in_the_solidus_channel(self) -> None:
        for post in self.replay.client.sent:
            self.assertEqual(post.chat, DEST)
            self.assertIsNone(post.parse_mode, "explicit entities only")
            self.assertLessEqual(utf16_len(post.text), 4096)
            if post.kind == "photo":
                self.assertLessEqual(utf16_len(post.text), sender.CAPTION_LIMIT)
            for entity in post.entities:
                self.assertGreaterEqual(entity.offset, 0)
                self.assertGreater(entity.length, 0)
                self.assertLessEqual(entity.offset + entity.length, utf16_len(post.text), post.text)

    # updates and threading
    def test_every_update_replies_to_its_own_signal(self) -> None:
        today = set(EXPECTED) - {ZERO_STOP_REF}
        posted = 0
        for mid, _, kind, ref, _ in DAY:
            if kind == "signal" or ref not in today:
                continue
            posts = self.replay.posts_by_msg[mid]
            self.assertEqual(self.replay.outcomes[mid], relay.POSTED, f"update {mid} {kind} {ref}")
            self.assertEqual(len(posts), 1, f"update {mid}")
            self.assertEqual(posts[0].kind, "text", "updates are text replies")
            self.assertEqual(posts[0].reply_to, self.dest_of_ref(ref), f"update {mid} {kind} {ref}")
            posted += 1
        self.assertEqual(posted, 29)

    def test_update_texts_say_what_happened(self) -> None:
        heads = {
            "fill": "ZONE",
            "cancel": "CANCELLED",
            "sl": "SL HIT",
            "tp1": "TP1",
            "tp2": "TP2",
            "tp3": "TP3",
        }
        for mid, _, kind, ref, text in DAY:
            if kind == "signal" or ref not in EXPECTED or ref == ZERO_STOP_REF:
                continue
            post = self.replay.posts_by_msg[mid][0]
            self.assertIn(heads[kind], post.text, f"{mid} {kind}")
            pips = re.search(r"\(([+-]\d+(?:\.\d+)?) pips\)", text)
            if pips:
                shown = re.search(r"(\d+(?:\.\d+)?) PIPS", post.text)
                self.assertIsNotNone(shown, f"{mid}: {post.text}")
                self.assertEqual(float(shown.group(1)), abs(float(pips.group(1))), f"{mid} pips")

    def test_tp2_before_tp1_still_threads_under_the_signal(self) -> None:
        dest = self.dest_of_ref("1796840820000S")
        for mid in (3194, 3195, 3196):
            self.assertEqual(self.replay.posts_by_msg[mid][0].reply_to, dest)

    def test_cancel_then_new_signal_threads_correctly(self) -> None:
        # (cancel of the old signal, new signal one minute later, its own later update)
        pairs = ((3172, 3173, 3174), (3182, 3183, 3184), (3184, 3185, 3186), (3189, 3190, 3191))
        for cancel_mid, new_mid, next_mid in pairs:
            cancel = self.replay.posts_by_msg[cancel_mid][0]
            new_signal = self.signal_post(new_mid)
            follow = self.replay.posts_by_msg[next_mid][0]
            old_ref = DAY[[r[0] for r in DAY].index(cancel_mid)][3]
            self.assertEqual(cancel.reply_to, self.dest_of_ref(old_ref))
            self.assertNotEqual(cancel.reply_to, new_signal.id)
            self.assertIsNone(new_signal.reply_to)
            self.assertEqual(follow.reply_to, new_signal.id, f"{next_mid} belongs to the new signal")

    def test_update_for_a_signal_from_another_day_is_not_posted(self) -> None:
        self.assertEqual(self.replay.posts_by_msg[3153], [])
        self.assertEqual(self.replay.outcomes[3153], relay.HANDLED)
        self.assertIsNone(self.replay.ledger.get_signal(PREVIOUS_DAY_REF))

    def test_text_that_is_not_an_alert_is_ignored(self) -> None:
        client = FakeClient()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "l.sqlite3")
            try:
                r = relay.Relay(client, ledger, LOG, chart=None, clock=lambda: at(DAY[0][1]).timestamp())
                note = intake(9, DAY[0][1], "Webhook test: hello from the bot")
                self.assertEqual(asyncio.run(r.handle(note, "live")), relay.HANDLED)
            finally:
                ledger.close()
        self.assertEqual(client.sent, [])

    # replays
    def test_replaying_the_day_again_posts_nothing(self) -> None:
        self.assertEqual(self.replay.replay_sent, {"same_ids": 0, "new_ids": 0, "catchup": 0})
        for name in ("same_ids", "new_ids"):
            self.assertEqual(set(self.replay.replay_outcomes[name]), {relay.HANDLED}, name)
        last = max(row[0] for row in DAY) + CATCHUP_ID_OFFSET
        self.assertEqual(self.replay.replay_outcomes["catchup_checkpoint"], [str(last)])
        self.assertEqual(len(self.replay.client.sent), self.replay.first_pass_count)
        self.assertEqual(self.replay.day_after, self.replay.day_before, "the replays changed no trade")

    # ledger
    def test_ledger_day_matches_the_messages(self) -> None:
        rows = {row.signal.ref: row for row in self.replay.day_before}
        self.assertEqual(sorted(rows), sorted(EXPECTED))
        for ref, (state, pips, r) in EXPECTED.items():
            row = rows[ref]
            self.assertEqual(row.state, state, ref)
            self.assertEqual(row.result_pips, pips, ref)
            self.assertEqual(row.result_r, r, ref)
            self.assertEqual(dt.datetime.fromtimestamp(row.posted_at, dt.timezone.utc).date(), DAY_DATE)
        filled = {m[3] for m in DAY if m[2] in ("fill", "sl", "tp1", "tp2", "tp3")} & set(EXPECTED)
        self.assertEqual({ref for ref, row in rows.items() if row.filled_at is not None}, filled)
        self.assertEqual(round(sum(r.result_pips or 0 for r in rows.values()), 1), EXPECTED_NET_PIPS)
        self.assertEqual(round(sum(r.result_r or 0 for r in rows.values()), 2), EXPECTED_NET_R)
        self.assertEqual(
            sorted(r.signal.ref for r in self.replay.ledger.open_trades()),
            ["1796790240000B", "1796819400000S"],
            "TP1 reached, no stop or TP3 yet",
        )

    # scheduled and built posts
    def test_scheduler_ran_each_weekday_job_once(self) -> None:
        # At 00:00 UTC it is still 8 Dec in New York, past 09:30 there: the fresh start seeds that one, unsent.
        self.assertEqual(self.replay.actions[0], ("00:00:00", "new_york_open", "seeded"))
        jobs = [(job, outcome) for _, job, outcome in self.replay.actions[1:]]
        self.assertEqual(
            jobs,
            [("news", "posted"), ("london_open", "posted"), ("new_york_open", "posted"), ("eod", "posted")],
        )
        self.assertEqual(self.downloads, 1, "one calendar download, then the cache")

    def test_end_of_day_post_matches_the_ledger(self) -> None:
        post = self.replay.posts_by_job["eod"]
        self.assertEqual(len(post), 1)
        text = post[0].text
        # 22:05 UTC reports the current UTC day; eod.py decides the title ("End of day" since review S8)
        self.assertTrue("End of day" in text or "Today so far" in text, text)
        self.assertIn(eod.day_label(DAY_DATE), text)
        expected = {
            "Signals": "20",
            "Filled": "9",
            "Cancelled": "10",
            "TP1 or better": "3",
            "Stopped": "6",
            "Still open": "2",
            "Pending": "1",
        }
        for label, value in expected.items():
            self.assertEqual(caption_number(text, label), value, label)
        self.assertEqual(caption_number(text, "Net"), "-338.7 pips · -1.5R")
        if HAVE_IMAGES:
            self.assertEqual(post[0].kind, "photo")
            self.assertTrue(post[0].png and post[0].png.startswith(PNG_MAGIC))

    def test_end_of_day_after_midnight_reports_the_full_day(self) -> None:
        post = self.replay.eod_complete
        self.assertIsNotNone(post)
        self.assertIn("End of day", post.text)
        self.assertIn(eod.day_label(DAY_DATE), post.text)
        for label, value in (("Signals", "20"), ("Filled", "9"), ("Cancelled", "10"), ("Stopped", "6")):
            self.assertEqual(caption_number(post.text, label), value, label)
        self.assertEqual(caption_number(post.text, "Net"), "-338.7 pips · -1.5R")
        self.assertNotIn("Still open", post.text)
        self.assertLessEqual(utf16_len(post.text), sender.CAPTION_LIMIT)
        if HAVE_IMAGES:
            self.assertTrue(post.image_png and post.image_png.startswith(PNG_MAGIC))

    def test_london_open_counts_only_what_had_happened_by_08_00(self) -> None:
        posts = self.replay.posts_by_job["london_open"]
        self.assertEqual(len(posts), 1)
        text = posts[0].text
        self.assertIn("LONDON SESSION OPEN", text)
        self.assertIn("Signals today: 7", text)  # 3152 to 3168
        self.assertIn("Open trades: 1", text)  # 3165 after TP1
        self.assertIn("BUY from 3766.405", text)
        self.assertNotIn("Pending orders", text)
        self.assertIsNone(posts[0].reply_to)

    def test_new_york_open_counts_only_what_had_happened_by_14_30_utc(self) -> None:
        posts = self.replay.posts_by_job["new_york_open"]
        self.assertEqual(len(posts), 1)
        text = posts[0].text
        self.assertIn("NEW YORK SESSION OPEN", text)
        self.assertIn("Signals today: 12", text)  # 3152 to 3181
        self.assertIn("Open trades: 2", text)  # 3165 and 3178 after TP1
        self.assertIn("Pending orders: 1", text)  # 3181, cancelled only at 14:57
        self.assertIn("BUY LIMIT at 3775.180", text)

    def test_week_recap_numbers_match_the_ledger(self) -> None:
        text = self.replay.week_recap.text
        for line in (
            "Signals: 20",
            "Filled: 9",
            "Reached TP1 or better: 3",
            "Stopped: 6",
            "Cancelled: 10",
            "Net pips: -338.7",
            "Net R: -1.50R",
            "Still open: 2",  # the two trades still running after TP1
            "Best trade: SELL from 3783.515, +104.7 pips (+3.00R)",  # the largest gain in pips
        ):
            self.assertIn(line, text)
        worst = text.split("Worst trade:")[1].splitlines()[0]
        self.assertIn("-271.3 pips (-1.00R)", worst, "the largest loss in pips")
        self.assertIn(desk.RESULTS_LABEL, text)

    def test_news_post_lists_the_fixture_day(self) -> None:
        posts = self.replay.posts_by_job["news"]
        self.assertEqual(len(posts), 1)
        text = posts[0].text
        self.assertIn("USD NEWS TODAY", text)
        self.assertIn("Wed 9 Dec 2026", text)
        for title, ny_time in (("Core Retail Sales m/m", "08:30"), ("Retail Sales m/m", "08:30")):
            self.assertIn(title, text)
            self.assertIn(ny_time + " NY", text)
        self.assertNotIn("Bowman", text, "low impact events stay out")
        self.assertTrue(text.rstrip().endswith(theme.DISCLAIMER) or theme.DISCLAIMER in text)
        if HAVE_IMAGES:
            self.assertEqual(posts[0].kind, "photo")

    def test_no_invented_people_or_claims_in_any_post(self) -> None:
        banned = re.compile(
            r"\b(analyst|our team|members|subscribers|win rate|winrate|guaranteed|testimonial|I took|we took)\b",
            re.IGNORECASE,
        )
        texts = [p.text for p in self.replay.client.sent] + [self.replay.eod_complete.text]
        texts.append(self.replay.week_recap.text)
        for text in texts:
            self.assertIsNone(banned.search(text), text)


class OffSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_starts_no_task_and_adds_no_handler(self) -> None:
        for value in (None, "", "0", "true", "yes"):
            client = FakeClient()
            owner = SimpleNamespace(client=client, DATA_DIR=Path(tempfile.gettempdir()))
            started: list[str] = []

            def supervised(name: str, factory: Any) -> None:
                started.append(name)

            env = {k: v for k, v in os.environ.items() if not k.startswith("SOLIDUS_")}
            env["SOLIDUS_SOURCE_CHAT"] = str(SOURCE)
            env["SOLIDUS_SCHEDULE"] = "1"
            if value is not None:
                env["SOLIDUS_ENABLED"] = value
            with patch.dict(os.environ, env, clear=True), self.assertLogs(LOG, "WARNING") as logs:
                solidus_main.start(owner, LOG, supervised)
            self.assertEqual(started, [], value)
            self.assertEqual(client.handlers, [], value)
            self.assertEqual(client.sent, [], value)
            for attr in (
                solidus_main.RELAY_TASK_ATTR,
                solidus_main.SCHEDULE_TASK_ATTR,
                solidus_main.LEDGER_ATTR,
            ):
                self.assertFalse(hasattr(owner, attr), (value, attr))
            self.assertEqual(sum("[SOLIDUS OFF]" in line for line in logs.output), 1, value)

    async def test_on_without_a_source_chat_idles_with_no_handler(self) -> None:
        client = FakeClient()
        owner = SimpleNamespace(client=client)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SOLIDUS_")}
        env["SOLIDUS_ENABLED"] = "1"
        with patch.dict(os.environ, env, clear=True), self.assertLogs(LOG, "WARNING") as logs:
            await asyncio.wait_for(relay.run_relay(owner, LOG, ledger=object()), 5)
        self.assertEqual(client.handlers, [])
        self.assertTrue(any("[SOLIDUS RELAY IDLE]" in line for line in logs.output))


class LiveWiringTests(unittest.IsolatedAsyncioTestCase):
    """run_relay as main.start runs it: a live NewMessage handler on the intake chat, then the catch-up."""

    async def test_live_handler_posts_a_signal_and_threads_its_fill(self) -> None:
        client = FakeClient()
        candles = FakeCandles()
        with tempfile.TemporaryDirectory() as tmp:
            owner = SimpleNamespace(client=client, DATA_DIR=Path(tmp), EMOJI_REGISTRY=None)
            ledger = Ledger(Path(tmp) / "solidus_ledger.sqlite3")
            env = {k: v for k, v in os.environ.items() if not k.startswith("SOLIDUS_")}
            env.update({"SOLIDUS_ENABLED": "1", "SOLIDUS_SOURCE_CHAT": str(SOURCE), "DATA_DIR": tmp})
            now = dt.datetime.now(dt.timezone.utc)
            signal_text = DAY[-1][4]
            fill_text = (
                "✅ ZONE ACTIVE — XAUUSD BUY\n\nFilled at 3755.220. Tracking has started.\n\n🔑 Ref: "
                + DAY[-1][3]
            )
            signal = SimpleNamespace(id=50, message=signal_text, date=now, reply_to=None)
            fill = SimpleNamespace(id=51, message=fill_text, date=now, reply_to=None)
            task: Optional[asyncio.Task[None]] = None
            try:
                with patch.dict(os.environ, env, clear=True), patch.object(
                    tv_candles, "fetch_bars", candles.fetch_bars
                ):
                    candles.aim(entry_of(signal_text), "BUY", now)
                    task = asyncio.ensure_future(relay.run_relay(owner, LOG, ledger))
                    for _ in range(600):
                        if client.handlers:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(client.handlers), 1, "one live handler on the intake chat")
                    handler, _ = client.handlers[0]
                    await handler(SimpleNamespace(message=signal))
                    await handler(SimpleNamespace(message=fill))
                    await handler(SimpleNamespace(message=signal))  # a duplicate live event
            finally:
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                ledger.close()
        self.assertEqual(len(client.sent), 2, [s.text for s in client.sent])
        first, second = client.sent
        self.assertIsNone(first.reply_to)
        self.assertEqual(first.kind, "photo" if HAVE_IMAGES else "text")
        self.assertEqual(second.reply_to, first.id)
        self.assertEqual(client.handlers, [], "the handler is removed when the relay stops")
        self.assertTrue(client.removed)


class WorkerImportTests(unittest.TestCase):
    def test_worker_fixed_still_imports_and_solidus_stays_off(self) -> None:
        """Import the real MAIN worker in a child process (placeholder login, no network, temp folder),
        then run the Solidus start hook with SOLIDUS_ENABLED unset: no task, no handler.
        """
        script = (
            "import logging\n"
            "import telegram_worker.worker_fixed as w\n"
            "from telegram_worker.solidus.main import start\n"
            "assert 'start_solidus' in __import__('inspect').getsource(w.main)\n"
            "before = len(w.client.list_event_handlers())\n"
            "calls = []\n"
            "start(w, logging.getLogger('t'), lambda name, factory: calls.append(name))\n"
            "after = len(w.client.list_event_handlers())\n"
            "print('RESULT', before, after, calls, hasattr(w, 'SOLIDUS_RELAY_TASK'))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            blank = Path(tmp) / "blank.sqlite3"
            conn = sqlite3.connect(blank)
            conn.execute("CREATE TABLE t (x)")
            conn.commit()
            conn.close()
            keep = (
                "PATH",
                "SYSTEMROOT",
                "SYSTEMDRIVE",
                "TEMP",
                "TMP",
                "HOME",
                "USERPROFILE",
                "LANG",
                "WINDIR",
            )
            env = {k: os.environ[k] for k in keep if k in os.environ}
            env.update(
                {
                    "API_ID": "1",
                    "API_HASH": "placeholder",
                    "SESSION_B64": base64.b64encode(blank.read_bytes()).decode(),
                    "DATA_DIR": str(Path(tmp) / "data"),
                    "PYTHONPATH": str(ROOT),
                    "PYTHONIOENCODING": "utf-8",
                }
            )
            done = subprocess.run(
                [sys.executable, "-c", script],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
        if "ModuleNotFoundError" in done.stderr and "telegram_worker" not in done.stderr.splitlines()[-1]:
            self.skipTest(f"worker dependency not installed here: {done.stderr.splitlines()[-1]}")
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        result = [line for line in done.stdout.splitlines() if line.startswith("RESULT")]
        self.assertEqual(len(result), 1, done.stdout[-2000:])
        _, before, after, calls, task = result[0].split(" ", 4)
        self.assertEqual(after, before, "the off switch added no event handler")
        self.assertEqual((calls, task), ("[]", "False"), "the off switch started no task")


if __name__ == "__main__":
    unittest.main()
