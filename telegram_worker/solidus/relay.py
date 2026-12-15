"""Solidus intake relay: raw engine alerts in the intake chat -> house-style posts in the Solidus channel.

A twin of samgtrades_relay.py, simpler because the intake is text only (no albums, no media, no
reply links):
- live: events.NewMessage on config.source_chat();
- catch-up: every CATCHUP_SECONDS the posts after a durable checkpoint (DATA_DIR/CATCHUP_FILENAME) are
  read back and handled, with the same contiguous-checkpoint, stale and give-up rules as _CatchUp there;
- dedupe: ledger.seen_source/mark_source per intake message id, plus the ledger's own ref and
  (ref, kind) uniqueness, all under one asyncio.Lock;
- sends are write-ahead in the ledger ("sending" before, "sent" or "failed" after): only a send that
  raised is retried, so nothing is ever posted twice; ledger calls run in a thread, never on the loop;
- a signal with a zero stop distance (SL on the entry) is recorded and logged, not posted;
- the owner gets a Saved Messages alert (alerts.notify, at most once per key per 12 h) when the intake or
  the channel cannot be resolved, the catch-up gives up on a message, or three charts in a row fail;
- a signal goes out as its chart photo with the house text as caption (text only when the chart fails or
  takes longer than CHART_TIMEOUT_SECONDS); an update replies under its signal's channel message, found
  by Ref through the ledger;
- text that is not an engine alert is never forwarded; a stale alert is recorded in the ledger so the
  day's numbers stay right, but not posted.
Nothing here raises into the worker: run_relay logs with a [SOLIDUS ...] tag and retries.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from telethon import events
from telethon.errors import ChannelPrivateError, FloodWaitError

from telegram_worker import state_store
from telegram_worker.solidus import config
from telegram_worker.solidus.ledger import is_final as ledger_is_final
from telegram_worker.solidus.types import Post, Signal, Update

CATCHUP_FILENAME = "solidus_relay_catchup_v1.json"
WEBHOOK_CATCHUP_FILENAME = "solidus_webhook_catchup_v1.json"
CATCHUP_PAGE = 50
GIVE_UP_SECONDS = 3600
RETRY_SECONDS = 30
HANDLER_ATTR = "SOLIDUS_RELAY_HANDLER"

FORMATTER_MODULE = "telegram_worker.solidus.formatter"
CHART_MODULE = "telegram_worker.solidus.chart"
SENDER_MODULE = "telegram_worker.solidus.sender"
LEDGER_MODULE = "telegram_worker.solidus.ledger"
ALERTS_MODULE = "telegram_worker.solidus.alerts"
CHART_ALERT_AFTER = 3  # chart fallbacks in a row before the owner is told
DEST_RETRY_SECONDS = 300  # the channel cannot be resolved: try again this often

# Ledger send status values (telegram_worker.solidus.ledger), repeated so tests can use a fake ledger.
SENDING = "sending"
FAILED_STATUS = "failed"
NOT_POSTED = "not_posted"

# Outcomes of Relay.handle
POSTED = "posted"
HANDLED = "handled"  # nothing left to do (ignored, duplicate, stale, recorded only)
FAILED = "failed"  # the send failed: retry later, the message is not marked as seen
GONE = "gone"  # live tracker only: the trade is already over


def data_dir(owner_module: Any) -> Path:
    """DATA_DIR of the worker module, as the SamGtrades relay finds it."""
    value = Path(getattr(owner_module, "DATA_DIR", Path("./data")))
    value.mkdir(parents=True, exist_ok=True)
    return value


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _save_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def _message_text(message: Any) -> str:
    return (
        getattr(message, "message", None)
        or getattr(message, "raw_text", None)
        or getattr(message, "text", None)
        or ""
    )


def _message_id(message: Any) -> int:
    try:
        return int(getattr(message, "id", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _zero_stop(sig: Signal) -> bool:
    """A signal whose stop sits on its entry (0 pips): no risk to measure, never posted."""
    try:
        return abs(float(sig.entry) - float(sig.sl)) < 1e-9 or float(sig.sl_pips) == 0.0
    except (TypeError, ValueError):
        return False


def _message_time(message: Any) -> Optional[float]:
    date = getattr(message, "date", None)
    try:
        return float(date.timestamp()) if date is not None else None
    except Exception:
        return None


class Relay:
    """Handles one intake message at a time. Modules are injectable for tests.

    Sends are write-ahead (S2, S5): the signal or update is recorded with status "sending" before the send,
    then "sent" with the channel id after, or "failed" when the send raised. Only "failed" is retried, so a
    crash or a ledger error after Telegram accepted a post can never post it again (at most once). Every
    ledger call runs in a thread (asyncio.to_thread), so a slow or locked SQLite file never blocks the loop.
    """

    def __init__(
        self,
        client: Any,
        ledger: Any,
        logger: logging.Logger,
        *,
        formatter: Any = None,
        chart: Any = None,
        sender: Any = None,
        clock: Callable[[], float] = time.time,
        registry: Callable[[], Any] = lambda: None,
        alerts: Any = None,
    ) -> None:
        self.client = client
        self.ledger = ledger
        self.log = logger
        self.formatter = formatter if formatter is not None else importlib.import_module(FORMATTER_MODULE)
        self.chart = chart  # None: signals go out as text
        self.sender = sender if sender is not None else importlib.import_module(SENDER_MODULE)
        self.clock = clock
        self.registry = registry  # the worker's custom-emoji registry once it has loaded, else None
        self.alerts = alerts if alerts is not None else importlib.import_module(ALERTS_MODULE)
        self.lock = asyncio.Lock()
        # Channel ids of posts Telegram accepted whose ledger write failed: replies still thread under
        # them, and the write is retried on the next message. Never a reason to send again.
        self.pending_dest: dict[str, int] = {}
        self.pending_update_dest: dict[tuple[str, str], int] = {}
        self.chart_fallbacks = 0  # in a row; CHART_ALERT_AFTER of them alert the owner
        self.version = 0  # goes up with every signal or update handled: the live tracker rereads the ledger

    async def db(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One ledger call off the event loop."""
        return await asyncio.to_thread(method, *args, **kwargs)

    def alert(self, key: str, text: str) -> None:
        try:
            self.alerts.notify_soon(self.client, self.log, key, text)
        except Exception as exc:  # an alert must never stop a post
            self.log.warning("[SOLIDUS ALERT FAILED] key=%s %s: %s", key, type(exc).__name__, exc)

    async def handle(self, message: Any, reason: str) -> str:
        """POSTED, HANDLED or FAILED. Only an unexpected error propagates (the caller logs it)."""
        mid = _message_id(message)
        async with self.lock:
            await self._flush_pending()
            if mid and await self.db(self.ledger.seen_source, mid):
                return HANDLED
            outcome = await self._handle(message, mid, reason)
            self.version += 1
            if outcome != FAILED and mid:
                await self.db(self.ledger.mark_source, mid)
            return outcome

    async def handle_update(self, upd: Update, reason: str, *, final: bool = False) -> str:
        """An update found by the live price tracker (live.py): POSTED, HANDLED (already posted), FAILED, or
        GONE when the trade already ended or was cancelled. final: it ends the trade, so what the engine
        says about the trade afterwards is dropped."""
        async with self.lock:
            await self._flush_pending()
            row = await self.db(self.ledger.trade, upd.ref)
            if row is None or ledger_is_final(row):
                return GONE
            outcome = await self._update(None, 0, upd, reason)
            if final and outcome != FAILED:
                await self.db(self.ledger.mark_live_final, upd.ref)
            self.version += 1
            return outcome

    async def _flush_pending(self) -> None:
        for ref, dest in list(self.pending_dest.items()):
            try:
                await self.db(self.ledger.set_dest_msg, ref, dest)
                self.pending_dest.pop(ref, None)
                self.log.warning("[SOLIDUS RECORD RETRIED] ref=%s dest_msg=%s", ref, dest)
            except Exception:
                break
        for (ref, kind), dest in list(self.pending_update_dest.items()):
            try:
                await self.db(self.ledger.set_update_dest, ref, kind, dest)
                self.pending_update_dest.pop((ref, kind), None)
                self.log.warning("[SOLIDUS RECORD RETRIED] ref=%s kind=%s dest_msg=%s", ref, kind, dest)
            except Exception:
                break

    def is_stale(self, message: Any) -> tuple[bool, Optional[float]]:
        sent_at = _message_time(message)
        if sent_at is None:
            return False, None
        age = self.clock() - sent_at
        return age > config.STALE_SECONDS, age

    async def _handle(self, message: Any, mid: int, reason: str) -> str:
        text = _message_text(message)
        parsed = self.formatter.parse_alert(text) if text else None
        if parsed is None:
            self.log.info("[SOLIDUS IGNORED] source_msg=%s reason=%s not_an_alert=True", mid, reason)
            return HANDLED
        if isinstance(parsed, Signal):
            return await self._signal(message, mid, parsed, reason)
        if isinstance(parsed, Update):
            return await self._update(message, mid, parsed, reason, text)
        self.log.warning("[SOLIDUS IGNORED] source_msg=%s parsed=%s", mid, type(parsed).__name__)
        return HANDLED

    async def _chart_png(self, sig: Signal) -> Optional[bytes]:
        if self.chart is None:
            return None
        started = time.monotonic()
        try:
            png = await asyncio.wait_for(self.chart.render_signal_png(sig), config.CHART_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # timeout or a chart bug: the signal goes out as text
            self.log.warning(
                "[SOLIDUS CHART FALLBACK] ref=%s %s: %s SENT_AS_TEXT=True", sig.ref, type(exc).__name__, exc
            )
            return self._chart_fell_back(sig)
        if not png:
            self.log.warning("[SOLIDUS CHART FALLBACK] ref=%s reason=no_image SENT_AS_TEXT=True", sig.ref)
            return self._chart_fell_back(sig)
        self.chart_fallbacks = 0
        self.log.info("[SOLIDUS CHART READY] ref=%s seconds=%.1f", sig.ref, time.monotonic() - started)
        return bytes(png)

    def _chart_fell_back(self, sig: Signal) -> Optional[bytes]:
        """Count a fallback (alert after CHART_ALERT_AFTER in a row); the signal goes out as text: None."""
        self.chart_fallbacks += 1
        if self.chart_fallbacks >= CHART_ALERT_AFTER:
            self.alert(
                "chart_fallback",
                f"{self.chart_fallbacks} Solidus signals in a row went out as text without their chart"
                f" (last ref {sig.ref}). Check the candle source and the chart renderer.",
            )
        return None

    async def _signal(self, message: Any, mid: int, sig: Signal, reason: str) -> str:
        status = await self.db(self.ledger.signal_status, sig.ref)
        if status == SENDING:
            self.log.error(
                "[SOLIDUS SEND AMBIGUOUS] source_msg=%s ref=%s outcome_unknown=True NOT_RESENT=True",
                mid,
                sig.ref,
            )
            return HANDLED
        if status is not None and status != FAILED_STATUS:
            self.log.warning("[SOLIDUS DUPLICATE SIGNAL] source_msg=%s ref=%s NOT_POSTED=True", mid, sig.ref)
            return HANDLED
        if _zero_stop(sig):
            await self._signal_not_posted(message, sig, status)
            self.log.warning(
                "[SOLIDUS ZERO STOP NOT POSTED] source_msg=%s ref=%s entry=%s sl=%s RECORDED=True",
                mid,
                sig.ref,
                sig.entry,
                sig.sl,
            )
            return HANDLED
        stale, age = self.is_stale(message)
        if stale:
            await self._signal_not_posted(message, sig, status)
            self.log.warning(
                "[SOLIDUS STALE NOT POSTED] kind=signal source_msg=%s ref=%s age=%ss max=%ss RECORDED=True",
                mid,
                sig.ref,
                int(age or 0),
                config.STALE_SECONDS,
            )
            return HANDLED
        formatted = self.formatter.format_signal(sig, registry=self.registry())
        name = "signal_" + sig.ref
        png = await self._chart_png(sig)
        # One SENDS guard over the write-ahead row, the send and the write that records it, so a SIGTERM
        # drain waits for all three and a shutdown never leaves a "sending" row for a post that never
        # started. The sender sleeps at most FLOODWAIT_INLINE_SECONDS inside it (S7).
        async with state_store.SENDS.sending():
            if status is None:
                created = await self.db(
                    self.ledger.record_signal,
                    sig,
                    posted_at=self.clock(),
                    dest_msg_id=None,
                    source="live",
                    status=SENDING,
                )
                if not created:
                    self.log.warning(
                        "[SOLIDUS DUPLICATE SIGNAL] source_msg=%s ref=%s NOT_POSTED=True", mid, sig.ref
                    )
                    return HANDLED
            else:
                await self.db(self.ledger.set_signal_status, sig.ref, SENDING)
            dest_id = await self.sender.send_post(
                self.client,
                Post(text=formatted.text, entities=list(formatted.entities), image_png=png, name=name),
            )
            if dest_id is None and png:
                self.log.warning("[SOLIDUS PHOTO SEND FAILED] ref=%s RETRY_AS_TEXT=True", sig.ref)
                dest_id = await self.sender.send_post(
                    self.client, Post(text=formatted.text, entities=list(formatted.entities), name=name)
                )
            if dest_id is None:
                await self._mark_failed(
                    self.ledger.set_signal_status, (sig.ref, FAILED_STATUS), sig.ref, "signal"
                )
                self.log.warning("[SOLIDUS SIGNAL NOT SENT] source_msg=%s ref=%s RETRY=True", mid, sig.ref)
                return FAILED
            try:
                await self.db(self.ledger.set_dest_msg, sig.ref, dest_id)
            except Exception as exc:  # it is out: never resent; keep the id so replies still thread
                self.pending_dest[sig.ref] = dest_id
                self.log.error(
                    "[SOLIDUS RECORD FAILED] ref=%s dest_msg=%s %s: %s NOT_RESENT=True",
                    sig.ref,
                    dest_id,
                    type(exc).__name__,
                    exc,
                )
        self.log.warning(
            "[SOLIDUS SIGNAL POSTED] source_msg=%s ref=%s dest_msg=%s photo=%s reason=%s",
            mid,
            sig.ref,
            dest_id,
            bool(png),
            reason,
        )
        return POSTED

    async def _signal_not_posted(self, message: Any, sig: Signal, status: Optional[str]) -> None:
        if status is None:
            await self.db(
                self.ledger.record_signal,
                sig,
                posted_at=_message_time(message) or self.clock(),
                dest_msg_id=None,
                source="live",
                status=NOT_POSTED,
            )
        else:
            await self.db(self.ledger.set_signal_status, sig.ref, NOT_POSTED)

    async def _mark_failed(
        self, method: Callable[..., Any], args: tuple[Any, ...], ref: str, what: str
    ) -> None:
        """Record a send that raised as retryable. If even that write fails the row stays "sending", which
        is never resent: at most once wins over a retry."""
        try:
            await self.db(method, *args)
        except Exception as exc:
            self.log.error(
                "[SOLIDUS RECORD FAILED] ref=%s %s marked=sending NOT_RETRIED=True %s: %s",
                ref,
                what,
                type(exc).__name__,
                exc,
            )

    async def _parent_dest(self, ref: str) -> Optional[int]:
        dest = await self.db(self.ledger.dest_msg_id, ref)
        return dest if dest is not None else self.pending_dest.get(ref)

    async def _after_tp(self, upd: Update, text: str) -> Optional[int]:
        """For a close: the target reached first, from the alert itself, else from the ledger."""
        reader = getattr(self.formatter, "close_after_tp", None)
        named = reader(text) if callable(reader) else None
        if named:
            return int(named)
        trade = getattr(self.ledger, "trade", None)
        row = await self.db(trade, upd.ref) if callable(trade) else None
        return int(row.tp_hit) if row is not None and row.tp_hit else None

    async def _has_target(self, ref: str) -> bool:
        if not config.live_enabled():
            return False
        row = await self.db(self.ledger.trade, ref)
        return row is not None and row.tp_hit > 0

    async def _overruled(self, upd: Update) -> bool:
        """An engine alert the live tracker already decided otherwise: the trade ended, or a cancel of an
        order that price had filled. Only with the tracker on; a ledger without it (tests) never overrules."""
        if not config.live_enabled():
            return False
        if await self.db(self.ledger.is_live_final, upd.ref):
            return await self.db(self.ledger.update_status, upd.ref, upd.kind) is None
        return upd.kind == "cancel" and await self.db(self.ledger.update_status, upd.ref, "fill") is not None

    async def _update(self, message: Any, mid: int, upd: Update, reason: str, text: str = "") -> str:
        parent = await self.db(self.ledger.get_signal, upd.ref)
        if parent is None:
            self.log.warning(
                "[SOLIDUS UPDATE UNKNOWN REF] source_msg=%s ref=%s kind=%s SKIPPED=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return HANDLED
        if message is not None and await self._overruled(upd):
            self.log.warning(
                "[SOLIDUS UPDATE OVERRULED] source_msg=%s ref=%s kind=%s live_price_decided=True NOT_POSTED=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return HANDLED
        if message is not None and upd.kind == "sl" and await self._has_target(upd.ref):
            # The tracker posted a target inside the fill candle, which the engine does not count.
            upd = Update(upd.ref, "close", upd.price, None)
        if await self.db(self.ledger.signal_status, upd.ref) == FAILED_STATUS:
            # Its signal is still waiting for a retry: hold the update so it follows the signal.
            self.log.warning(
                "[SOLIDUS UPDATE WAITS FOR SIGNAL] source_msg=%s ref=%s kind=%s RETRY=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return FAILED
        status = await self.db(self.ledger.update_status, upd.ref, upd.kind)
        if status == SENDING:
            self.log.error(
                "[SOLIDUS SEND AMBIGUOUS] source_msg=%s ref=%s kind=%s outcome_unknown=True NOT_RESENT=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return HANDLED
        if status is not None and status != FAILED_STATUS:
            self.log.warning(
                "[SOLIDUS DUPLICATE UPDATE] source_msg=%s ref=%s kind=%s NOT_POSTED=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return HANDLED
        at = _message_time(message) or self.clock()
        stale, age = self.is_stale(message)
        if stale:
            await self._update_not_posted(upd, at, status)
            self.log.warning(
                "[SOLIDUS STALE NOT POSTED] kind=%s source_msg=%s ref=%s age=%ss max=%ss RECORDED=True",
                upd.kind,
                mid,
                upd.ref,
                int(age or 0),
                config.STALE_SECONDS,
            )
            return HANDLED
        parent_msg = await self._parent_dest(upd.ref)
        if parent_msg is None:
            # Members never saw this signal (stale or not posted): an update under nothing would mislead.
            await self._update_not_posted(upd, at, status)
            self.log.warning(
                "[SOLIDUS UPDATE PARENT NOT POSTED] source_msg=%s ref=%s kind=%s RECORDED=True NOT_POSTED=True",
                mid,
                upd.ref,
                upd.kind,
            )
            return HANDLED
        registry = self.registry()
        if upd.kind == "close":
            formatted = self.formatter.format_update(
                upd, parent, registry=registry, after_tp=await self._after_tp(upd, text)
            )
        else:
            formatted = self.formatter.format_update(upd, parent, registry=registry)
        post = Post(text=formatted.text, entities=list(formatted.entities), name=f"{upd.kind}_{upd.ref}")
        replied_to: Optional[int] = parent_msg
        # One SENDS guard over the write-ahead row, the send and its record (see _signal).
        async with state_store.SENDS.sending():
            if status is None:
                created = await self.db(
                    self.ledger.record_update, upd, at=at, dest_msg_id=None, status=SENDING
                )
                if not created:
                    self.log.warning(
                        "[SOLIDUS DUPLICATE UPDATE] source_msg=%s ref=%s kind=%s NOT_POSTED=True",
                        mid,
                        upd.ref,
                        upd.kind,
                    )
                    return HANDLED
            else:
                await self.db(self.ledger.set_update_status, upd.ref, upd.kind, SENDING)
            dest_id = await self.sender.send_post(self.client, post, reply_to=parent_msg)
            if dest_id is None:
                replied_to = None
                self.log.warning(
                    "[SOLIDUS REPLY FALLBACK] ref=%s kind=%s reply_to=%s RETRY_WITHOUT_REPLY=True",
                    upd.ref,
                    upd.kind,
                    parent_msg,
                )
                dest_id = await self.sender.send_post(self.client, post)
            if dest_id is None:
                await self._mark_failed(
                    self.ledger.set_update_status, (upd.ref, upd.kind, FAILED_STATUS), upd.ref, upd.kind
                )
                self.log.warning(
                    "[SOLIDUS UPDATE NOT SENT] source_msg=%s ref=%s kind=%s RETRY=True",
                    mid,
                    upd.ref,
                    upd.kind,
                )
                return FAILED
            try:
                await self.db(self.ledger.set_update_dest, upd.ref, upd.kind, dest_id)
            except Exception as exc:  # it is out: never resent
                self.pending_update_dest[(upd.ref, upd.kind)] = dest_id
                self.log.error(
                    "[SOLIDUS RECORD FAILED] ref=%s kind=%s dest_msg=%s %s: %s NOT_RESENT=True",
                    upd.ref,
                    upd.kind,
                    dest_id,
                    type(exc).__name__,
                    exc,
                )
        self.log.warning(
            "[SOLIDUS UPDATE POSTED] source_msg=%s ref=%s kind=%s dest_msg=%s reply_to=%s reason=%s",
            mid,
            upd.ref,
            upd.kind,
            dest_id,
            replied_to,
            reason,
        )
        return POSTED

    async def _update_not_posted(self, upd: Update, at: float, status: Optional[str]) -> None:
        if status is None:
            await self.db(self.ledger.record_update, upd, at=at, dest_msg_id=None, status=NOT_POSTED)
        else:
            await self.db(self.ledger.set_update_status, upd.ref, upd.kind, NOT_POSTED)

    async def give_up(self, message: Any) -> None:
        """After GIVE_UP_SECONDS of failed sends: record what the alert says, stop retrying it."""
        mid = _message_id(message)
        async with self.lock:
            try:
                parsed = self.formatter.parse_alert(_message_text(message))
                at = _message_time(message) or self.clock()
                if isinstance(parsed, Signal):
                    status = await self.db(self.ledger.signal_status, parsed.ref)
                    if status is None or status == FAILED_STATUS:
                        await self._signal_not_posted(message, parsed, status)
                if (
                    isinstance(parsed, Update)
                    and await self.db(self.ledger.get_signal, parsed.ref) is not None
                ):
                    status = await self.db(self.ledger.update_status, parsed.ref, parsed.kind)
                    if status is None or status == FAILED_STATUS:
                        await self._update_not_posted(parsed, at, status)
            finally:
                if mid:
                    await self.db(self.ledger.mark_source, mid)


class CatchUp:
    """Reads the intake posts after a durable checkpoint every config.CATCHUP_SECONDS and handles the
    ones not seen yet. The checkpoint ("every post up to here is handled") only moves over a contiguous
    run of handled posts, so a later success never skips an earlier failure."""

    def __init__(
        self,
        client: Any,
        relay: Relay,
        source_chat: int,
        directory: Path,
        logger: logging.Logger,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client = client
        self.relay = relay
        self.source_chat = source_chat
        self.path = directory / CATCHUP_FILENAME
        self.log = logger
        self.clock = clock
        self.checkpoint: Optional[int] = None
        self.failures: dict[int, tuple[float, int]] = {}  # source id -> (first failure time, attempts)

    async def run(self, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        while True:
            try:
                if self.checkpoint is None:
                    self.checkpoint = await self.start()
                await self.run_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.warning("[SOLIDUS CATCHUP PASS FAILED] %s: %s", type(exc).__name__, exc)
            await sleep(config.CATCHUP_SECONDS)

    async def start(self) -> int:
        checkpoint = self.stored()
        if checkpoint is None:
            checkpoint = await self.first_checkpoint()
            self.save(checkpoint)
        self.log.warning(
            "[SOLIDUS CATCHUP READY] source=%s checkpoint=%s every=%ss stale_after=%ss",
            self.source_chat,
            checkpoint,
            config.CATCHUP_SECONDS,
            config.STALE_SECONDS,
        )
        return checkpoint

    def stored(self) -> Optional[int]:
        try:
            return int(_load_json(self.path)["catchup_last_id"])
        except (KeyError, TypeError, ValueError):
            return None

    def save(self, checkpoint: int) -> None:
        _save_json(self.path, {"catchup_last_id": int(checkpoint), "updated_at": time.time()})

    async def first_checkpoint(self) -> int:
        """The newest post in the intake chat: a first start sends nothing old."""
        newest = await self.client.get_messages(self.source_chat, limit=1)
        newest = [message for message in newest or [] if message is not None]
        return _message_id(newest[0]) if newest else 0

    async def run_pass(self) -> None:
        checkpoint = int(self.checkpoint or 0)
        raw = await self.client.get_messages(
            self.source_chat, min_id=checkpoint, reverse=True, limit=CATCHUP_PAGE
        )
        page = sorted(
            (m for m in list(raw or []) if m is not None and _message_id(m) > checkpoint), key=_message_id
        )
        advance = max([checkpoint] + [_message_id(m) for m in page])
        posted = []
        for message in page:
            mid = _message_id(message)
            outcome = await self.handle(message, mid)
            if outcome == "wait":
                advance = mid - 1
                break
            self.failures.pop(mid, None)
            if outcome == POSTED:
                posted.append(mid)
        if posted:
            self.log.warning("[SOLIDUS CATCHUP POSTED] source_ids=%s", posted)
        if advance > checkpoint:
            self.save(advance)
            self.checkpoint = advance

    async def handle(self, message: Any, mid: int) -> str:
        """POSTED, HANDLED or 'wait' (stop the pass here)."""
        now = self.clock()
        try:
            outcome = await self.relay.handle(message, "catchup")
        except FloodWaitError as exc:  # not the post's fault: retry next pass, uncounted
            self.log.warning("[SOLIDUS CATCHUP FLOODWAIT] source_msg=%s wait=%ss", mid, exc.seconds)
            return "wait"
        except Exception as exc:
            return await self.failed(message, mid, exc, now)
        if outcome == FAILED:
            return await self.failed(message, mid, RuntimeError("send failed"), now)
        return outcome

    async def failed(self, message: Any, mid: int, exc: BaseException, now: float) -> str:
        first_failure, attempts = self.failures.get(mid, (now, 0))
        attempts += 1
        self.failures[mid] = (first_failure, attempts)
        if now - first_failure >= GIVE_UP_SECONDS:
            self.log.error("[SOLIDUS GAVE UP] source_msg=%s attempts=%s", mid, attempts)
            self.relay.alert(
                f"gave_up:{mid}",
                f"Solidus gave up on intake message {mid} after {attempts} failed attempts over"
                f" {int(now - first_failure)}s. It is recorded in the ledger, not posted.",
            )
            try:
                await self.relay.give_up(message)
            except Exception as give_up_exc:
                self.log.warning(
                    "[SOLIDUS GIVE UP RECORD FAILED] source_msg=%s %s: %s",
                    mid,
                    type(give_up_exc).__name__,
                    give_up_exc,
                )
            return HANDLED
        self.log.warning(
            "[SOLIDUS CATCHUP RETRY] source_msg=%s attempts=%s %s: %s", mid, attempts, type(exc).__name__, exc
        )
        return "wait"


async def _load_chart(logger: logging.Logger) -> Any:
    """Import the chart module off the loop (matplotlib's first import can build a font cache)."""
    try:
        return await asyncio.to_thread(importlib.import_module, CHART_MODULE)
    except Exception as exc:
        logger.warning("[SOLIDUS CHART UNAVAILABLE] %s: %s SIGNALS_AS_TEXT=True", type(exc).__name__, exc)
        return None


def _detach_previous(owner_module: Any, client: Any) -> None:
    """A restart must not leave the last attempt's handler live: every alert would be handled twice."""
    handler = getattr(owner_module, HANDLER_ATTR, None)
    if handler is not None:
        try:
            client.remove_event_handler(handler)
        except Exception:
            pass
        setattr(owner_module, HANDLER_ATTR, None)


async def _run_webhook(owner_module: Any, logger: logging.Logger, relay: Relay) -> None:
    """Alerts straight from TradingView: the same relay and catch-up over webhook.Inbox."""
    from telegram_worker.solidus import webhook

    directory = data_dir(owner_module)
    inbox = await asyncio.to_thread(webhook.open_inbox, directory)
    server = None
    tracking: Optional[asyncio.Task[None]] = None
    try:
        catchup = CatchUp(inbox, relay, 0, directory, logger)
        catchup.path = directory / WEBHOOK_CATCHUP_FILENAME
        catchup.checkpoint = await catchup.start()  # before the first request can arrive
        receiver = webhook.Receiver(
            inbox, lambda message: relay.handle(message, "webhook"), relay.formatter.parse_alert, logger
        )
        server = await webhook.listen(receiver, config.webhook_port())
        logger.warning(
            "[SOLIDUS WEBHOOK READY] port=%s path=%s dest=%s live=True",
            config.webhook_port(),
            webhook.PATH,
            config.dest_chat(),
        )
        if config.live_enabled():
            from telegram_worker.solidus import live

            tracking = asyncio.create_task(live.Tracker(relay, logger).run())
        await catchup.run()
    finally:
        if tracking is not None:
            tracking.cancel()
            await asyncio.gather(tracking, return_exceptions=True)
        if server is not None:
            server.close()
        inbox.close()


async def _run_once(
    owner_module: Any, logger: logging.Logger, ledger: Any, source_chat: Optional[int]
) -> None:
    client = getattr(owner_module, "client", None)
    if client is None:
        raise RuntimeError("Main Telegram client is unavailable")
    if ledger is None:
        ledger_mod = importlib.import_module(LEDGER_MODULE)
        ledger = ledger_mod.Ledger(data_dir(owner_module) / "solidus_ledger.sqlite3")
    chart = await _load_chart(logger)
    relay = Relay(
        client, ledger, logger, chart=chart, registry=lambda: getattr(owner_module, "EMOJI_REGISTRY", None)
    )
    entity = await client.get_entity(source_chat) if source_chat is not None else None
    dest_chat = config.dest_chat()
    try:
        dest = await client.get_entity(dest_chat)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise DestUnresolved(f"{dest_chat}: {type(exc).__name__}: {exc}") from exc
    logger.warning(
        "[SOLIDUS RELAY ACCESS OK] source=%s title=%r dest=%s dest_title=%r chart=%s",
        source_chat,
        getattr(entity, "title", None),
        dest_chat,
        getattr(dest, "title", None),
        chart is not None,
    )

    if source_chat is None:
        await _run_webhook(owner_module, logger, relay)
        return

    async def on_new_message(event: Any) -> None:
        try:
            await relay.handle(event.message, "live")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the catch-up pass retries it
            logger.warning(
                "[SOLIDUS LIVE FAILED] source_msg=%s %s: %s",
                _message_id(getattr(event, "message", None)),
                type(exc).__name__,
                exc,
            )

    _detach_previous(owner_module, client)
    client.add_event_handler(on_new_message, events.NewMessage(chats=source_chat))
    setattr(owner_module, HANDLER_ATTR, on_new_message)
    logger.warning("[SOLIDUS RELAY READY] source=%s dest=%s live=True", source_chat, config.dest_chat())
    try:
        await CatchUp(client, relay, source_chat, data_dir(owner_module), logger).run()
    finally:
        _detach_previous(owner_module, client)


class DestUnresolved(RuntimeError):
    """The Solidus channel (config.dest_chat()) cannot be resolved by the worker account."""


def _alert(owner_module: Any, log: logging.Logger, key: str, text: str) -> None:
    try:
        alerts = importlib.import_module(ALERTS_MODULE)
        alerts.notify_soon(getattr(owner_module, "client", None), log, key, text)
    except Exception as exc:
        log.warning("[SOLIDUS ALERT FAILED] key=%s %s: %s", key, type(exc).__name__, exc)


def _is_access_error(exc: BaseException) -> bool:
    text = str(exc)
    return isinstance(exc, ChannelPrivateError) or (
        isinstance(exc, ValueError)
        and ("Could not find the input entity" in text or "Could not find input entity" in text)
    )


async def run_relay(owner_module: Any, log: logging.Logger, ledger: Any = None) -> None:
    """Run the Solidus relay for the life of the worker. Never raises (except cancellation)."""
    source_chat = None if config.webhook_enabled() else config.source_chat()
    if source_chat is None and not config.webhook_enabled():
        log.warning("[SOLIDUS RELAY IDLE] SOLIDUS_SOURCE_CHAT is not set; nothing to read")
        return
    while True:
        try:
            await _run_once(owner_module, log, ledger, source_chat)
            return
        except asyncio.CancelledError:
            raise
        except ImportError as exc:
            log.warning("[SOLIDUS RELAY STOPPED] %s: %s RETRY=False", type(exc).__name__, exc)
            return
        except DestUnresolved as exc:
            log.error("[SOLIDUS DEST UNRESOLVED] %s RETRY_IN=%ss", exc, DEST_RETRY_SECONDS)
            _alert(
                owner_module,
                log,
                "dest_unresolvable",
                f"Solidus cannot resolve its channel {config.dest_chat()} ({exc}). Nothing is posted until"
                " it can; check SOLIDUS_DEST_CHAT and that the account is an admin there.",
            )
            await asyncio.sleep(DEST_RETRY_SECONDS)
        except Exception as exc:
            if _is_access_error(exc):
                log.warning("[SOLIDUS RELAY STOPPED] source=%s error=%s RETRY=False", source_chat, exc)
                _alert(
                    owner_module,
                    log,
                    "intake_unresolvable",
                    f"Solidus cannot read its intake chat {source_chat} ({type(exc).__name__}: {exc})."
                    " The relay stopped until the next deploy; check SOLIDUS_SOURCE_CHAT and access.",
                )
                return
            log.warning(
                "[SOLIDUS RELAY WAIT/RETRY] %s: %s RETRY_IN=%ss", type(exc).__name__, exc, RETRY_SECONDS
            )
            await asyncio.sleep(RETRY_SECONDS)
