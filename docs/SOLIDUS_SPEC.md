# Solidus Signal Engine channel: build spec (14 Dec 2026)

Goal: a second signal pipeline in this repo, a twin of "SamGtrades To Exposed VIP" (telegram_worker/samgtrades_relay.py,
samgtrades_house_formatter.py, vip_signal_chart.py), for Daniel's own indicator "Solidus Signal Engine" and his new
channel -1005611057340, in a red and black theme.

## Flow
TradingView alert (Solidus Signal Engine, OANDA:XAUUSD 3m) -> webhook -> a Telegram bot posts the raw alert text into
a private intake chat (SOLIDUS_SOURCE_CHAT) -> the MAIN worker (KratosFX account, Telethon) reads it ->
formats it in the house style -> signal: chart photo with the text as caption; update: text reply under its signal ->
Solidus channel (SOLIDUS_DEST_CHAT, default -1005611057340). Daily scheduled posts go to the same channel.

## Raw alert texts (exactly what arrives in the intake chat; the bot keeps the text unchanged)
Signal:
  🎯 SIGNAL ALERT\nSELL LIMIT — XAUUSD\n\n📊 Timeframe: 3\n\n💰 Entry: 3664.550\n🛑 SL: 3668.430 (38.8 pips)\n\n
  ✅ TP1: 3661.640 (29.1 pips, 0.75R)\n✅ TP2: 3658.730 (58.2 pips, 1.5R)\n✅ TP3: 3652.910 (116.4 pips, 3R)\n\n🔑 Ref: 1797283260000S
  (see f_msgSignal in C:/Users/zammi/Projects/samg-replica/pine/solidus_signal_engine.pine for the exact tail and every other text)
Fill:    ✅ ZONE ACTIVE — XAUUSD SELL\n\nFilled at 3664.550. Tracking has started.\n\n🔑 Ref: <ref>
TP:      ✅ TP1 HIT — XAUUSD\n\nTake Profit reached at 3661.640 (+29.1 pips)\n\n...\n\n🔑 Ref: <ref>     (TP2, TP3 alike; TP3 says "Final target reached at")
Stop:    🛑 SL HIT — XAUUSD\n\nStop Loss reached at 3668.430 (-38.8 pips)\n\n...\n\n🔑 Ref: <ref>
Cancel:  🚫 CANCELLED — XAUUSD SELL\n\nLevel 3664.550 is no longer valid — a new range has formed.\n\n🔑 Ref: <ref>
Real examples of every kind (same format, other prices): C:/Users/zammi/Projects/samg-replica/data/messages.csv.
Every message carries "Ref: <13 digits><B or S>". The Ref ties an update to its signal: there are NO Telegram reply
links in the intake chat, so threading is by Ref through the ledger.

## Package telegram_worker/solidus/ (new; contract files already written, do not change them without the lead)
  __init__.py, types.py (Signal, Update, Formatted, Post), theme.py (palette, BRAND), config.py (env settings)   [lead]
  formatter.py   parse_alert(text) -> Signal | Update | None;  format_signal(sig) -> Formatted;
                 format_update(upd, parent: Signal | None) -> Formatted                                          [G3]
  chart.py       async render_signal_png(sig: Signal, *, bars=None) -> bytes | None  (never raises)              [G4]
  cards.py       shared Pillow/matplotlib helpers for branded red/black cards (header, table, footer)            [G4]
  ledger.py      SQLite ledger in DATA_DIR/solidus_ledger.sqlite3 (see below)                                    [G5]
  eod.py         async build_eod(now_utc, ledger) -> Post | None                                                 [G5]
  news.py        async build_news(now_utc) -> Post | None                                                        [G6]
  desk.py        build_session_open(now_utc, ledger, session) -> Post | None; build_week_recap(...)              [G7]
  schedule.py    async run_schedule(client, log, ledger)  (the only scheduler)                                   [G7]
  sender.py      async send_post(client, post: Post, *, reply_to=None) -> int | None                             [G2]
  relay.py       async run_relay(owner_module, log)                                                              [G2]
  main.py        start(owner_module, log, supervised) -> None                                                    [G2]

## Ledger API (G5 owns it; G2, G7 and the backfill call it)
  class Ledger:  __init__(path)            # creates tables; safe to open twice; all methods synchronous and quick
    record_signal(sig: Signal, *, posted_at: float, dest_msg_id: int | None, source: str = "live") -> bool   # False if ref exists
    set_dest_msg(ref, dest_msg_id) -> None
    get_signal(ref) -> Signal | None
    dest_msg_id(ref) -> int | None
    record_update(upd: Update, *, at: float, dest_msg_id: int | None) -> bool   # False if (ref, kind) already recorded
    seen_source(msg_id: int) -> bool ; mark_source(msg_id: int) -> None         # intake message ids already handled
    day(date_utc: datetime.date) -> list[TradeRow]      # every signal posted that UTC day with its updates so far
    week(monday_utc: datetime.date) -> list[TradeRow]
    open_trades() -> list[TradeRow]                     # filled, no final outcome yet
  TradeRow: signal, posted_at, filled_at, cancelled_at, tp_hit (0..3), stopped (bool), result_pips (float | None),
            result_r (float | None), state ("pending" | "open" | "tp1" | "tp2" | "tp3" | "stopped" | "cancelled").
  Result convention (plain, no blended money management): result = the furthest target reached, in pips and R
  (TP1 0.75R, TP2 1.5R, TP3 from the signal's own R), or the stop (-1R) when no target was reached first.
  A trade stopped after TP1 counts as TP1 reached. Cancelled and unfilled signals have no result.

## Rules for every module
- Existing modules are production for paying channels: do NOT edit any existing file, except the single start hook in
  worker_fixed.py (G2 only). Import helpers from existing modules read-only when useful (tv_candles.fetch_bars,
  state_store.SENDS, community_emoji_registry), otherwise copy the few lines you need.
- Nothing may raise into the worker: each public entry catches, logs with a "[SOLIDUS ...]" tag and continues.
- Off by default: config.enabled() false -> main.start logs "[SOLIDUS OFF]" once and returns; relay idles while
  config.source_chat() is None; the scheduler runs only when config.schedule_enabled().
- Sends go through sender.send_post only, inside `async with SENDS.sending()` (state_store), parse_mode=None with
  explicit entities, caption limit 1024 UTF-16 units (longer -> send the image and the text as two messages).
- Honest content only. No invented people, staff, analysts, member counts, testimonials, win rates or claims that
  humans made a call. The voice is one desk/brand: "Solidus Signal Engine". Numbers come from the ledger only.
  Backtest or theoretical results are always labelled as such. Every signal post ends with the disclaimer.
- Theme: telegram_worker/solidus/theme.py. Black background, off-white text, one red accent. No gradients, no emoji
  inside images, DejaVu Sans (matplotlib's bundled font), same canvas approach as vip_signal_chart.py (2000x1250).
- Text style: the Exposed VIP house style (see tests/test_samgtrades_house_style.py for exact layouts) with a red
  and black emoji set instead of blue. Custom emoji resolve like samgtrades_house_formatter.render_emoji: registry
  alias first, then a built-in id from an env var, then plain unicode; never raise. Use registry aliases that exist
  for red themes if present (RedLightning, Boom, RedCircle, RedCross) and plain unicode fallbacks
  (🔴 ⚫ ❌ ✔️ ⏹️) so it works with an empty registry.
- Python 3.13, black -l 110 --skip-magic-trailing-comma, pyflakes clean, type hints on every function.
  Tests: unittest, tests/test_solidus_<module>.py, no network, no real Telegram; skip chart tests when matplotlib
  is missing (CI has no matplotlib), as tests/test_vip_chart_photo.py does.
- Do not commit, push, deploy, or touch Railway. Do not run the worker. Do not edit route_table.py (it rebuilds ALT).
