"""The only way a Solidus post reaches Telegram.

send_post sends one Post to the Solidus channel (config.dest_chat()): a PNG with the text as its caption,
or plain text. Every send runs inside `async with SENDS.sending()` so a SIGTERM waits for it, with
parse_mode=None and the Post's explicit entities. A caption over CAPTION_LIMIT UTF-16 units goes out as
the image and then the text as a second message. It returns the destination message id (the text
message when the two are split) or None, and never raises.

Flood waits (S7): a wait of FLOODWAIT_INLINE_SECONDS or less is slept and retried in place; a longer one is
never slept inside SENDS.sending() (that would make the shared SIGTERM drain wait for it). The guard is
released first, and the post is retried after the sleep only when the caller allows that long a wait
(max_flood_sleep, the scheduler does); by default the send fails and the relay's catch-up retries it.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Awaitable, Callable, Optional

from telethon.errors import FloodWaitError

from telegram_worker import state_store
from telegram_worker.solidus import config
from telegram_worker.solidus.types import Post

log = logging.getLogger("solidus")

CAPTION_LIMIT = 1024  # Telegram caption length in UTF-16 units for a non-premium sender
FLOODWAIT_ATTEMPTS = 3
FLOODWAIT_MAX_SECONDS = 120  # the longest wait any caller may ask for; longer is always a failed send
FLOODWAIT_INLINE_SECONDS = 2  # the longest wait slept inside SENDS.sending()


class _FloodTooLong(Exception):
    """A flood wait longer than FLOODWAIT_INLINE_SECONDS: leave the send guard before deciding."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"flood wait {seconds}s")
        self.seconds = seconds


def utf16_len(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


def _message_id(sent: Any) -> Optional[int]:
    if isinstance(sent, list):
        sent = sent[0] if sent else None
    try:
        value = int(getattr(sent, "id", 0) or 0)
    except (TypeError, ValueError):
        return None
    return value or None


def _wait_seconds(exc: BaseException) -> int:
    return max(1, int(getattr(exc, "seconds", 1) or 1)) + 1


async def _with_floodwait(call: Callable[[], Awaitable[Any]], label: str) -> Any:
    """Runs inside SENDS.sending(): sleeps only short waits; a longer one raises _FloodTooLong."""
    for attempt in range(1, FLOODWAIT_ATTEMPTS + 1):
        try:
            return await call()
        except FloodWaitError as exc:
            wait_for = _wait_seconds(exc)
            if wait_for > FLOODWAIT_INLINE_SECONDS:
                raise _FloodTooLong(wait_for) from exc
            if attempt == FLOODWAIT_ATTEMPTS:
                raise
            log.warning("[SOLIDUS FLOODWAIT] label=%s attempt=%s wait=%ss", label, attempt, wait_for)
            await asyncio.sleep(wait_for)
    raise RuntimeError("unreachable")


def _png_file(png: bytes, name: str) -> io.BytesIO:
    handle = io.BytesIO(png)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name) or "post"
    handle.name = f"solidus_{safe}.png"  # the .png name makes Telethon send it as a photo
    return handle


async def _send_text(client: Any, chat: int, text: str, entities: list[Any], reply_to: Optional[int]) -> Any:
    return await _with_floodwait(
        lambda: client.send_message(
            chat,
            text,
            formatting_entities=entities or None,
            parse_mode=None,
            reply_to=reply_to,
            link_preview=False,
        ),
        "text",
    )


async def _send_image(
    client: Any, chat: int, png: bytes, name: str, caption: str, entities: list[Any], reply_to: Optional[int]
) -> Any:
    return await _with_floodwait(
        lambda: client.send_file(
            chat,
            _png_file(png, name),
            caption=caption or None,
            formatting_entities=(entities or None) if caption else None,
            parse_mode=None,
            reply_to=reply_to,
        ),
        "photo",
    )


async def _send_once(
    client: Any, chat: int, post: Post, text: str, entities: list[Any], reply_to: Optional[int]
) -> Optional[int]:
    png = post.image_png
    async with state_store.SENDS.sending():
        if png and utf16_len(text) <= CAPTION_LIMIT:
            return _message_id(await _send_image(client, chat, png, post.name, text, entities, reply_to))
        if png:
            image_id = _message_id(await _send_image(client, chat, png, post.name, "", [], reply_to))
            try:
                text_id = _message_id(await _send_text(client, chat, text, entities, reply_to))
            except Exception as exc:  # the image is out; report the text failure, keep the image id
                log.warning(
                    "[SOLIDUS SEND TEXT AFTER IMAGE FAILED] name=%s %s: %s",
                    post.name,
                    type(exc).__name__,
                    exc,
                )
                text_id = None
            return text_id or image_id
        return _message_id(await _send_text(client, chat, text, entities, reply_to))


async def send_post(
    client: Any,
    post: Post,
    *,
    reply_to: Optional[int] = None,
    max_flood_sleep: float = FLOODWAIT_INLINE_SECONDS,
) -> Optional[int]:
    """Send one post to the Solidus channel; the destination message id, or None if nothing was sent.
    A flood wait longer than max_flood_sleep (capped at FLOODWAIT_MAX_SECONDS) is a failed send.
    """
    try:
        chat = config.dest_chat()
        text = post.text or ""
        entities = list(post.entities or [])
        png = post.image_png
        if not text and not png:
            log.warning("[SOLIDUS SEND SKIPPED] name=%s reason=empty", post.name)
            return None
        limit = min(float(max_flood_sleep), float(FLOODWAIT_MAX_SECONDS))
        for attempt in range(1, FLOODWAIT_ATTEMPTS + 1):
            try:
                sent_id = await _send_once(client, chat, post, text, entities, reply_to)
                break
            except _FloodTooLong as exc:  # nothing was sent; the guard is already released here
                if exc.seconds > limit or attempt == FLOODWAIT_ATTEMPTS:
                    log.warning(
                        "[SOLIDUS FLOODWAIT] label=%s attempt=%s wait=%ss not_slept=True RETRY_LATER=True",
                        post.name,
                        attempt,
                        exc.seconds,
                    )
                    return None
                log.warning(
                    "[SOLIDUS FLOODWAIT] label=%s attempt=%s wait=%ss outside_send_guard=True",
                    post.name,
                    attempt,
                    exc.seconds,
                )
                await asyncio.sleep(exc.seconds)
        log.warning(
            "[SOLIDUS SENT] name=%s dest=%s dest_msg=%s photo=%s reply_to=%s",
            post.name,
            chat,
            sent_id,
            bool(png),
            reply_to,
        )
        return sent_id
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "[SOLIDUS SEND FAILED] name=%s reply_to=%s %s: %s",
            getattr(post, "name", "?"),
            reply_to,
            type(exc).__name__,
            exc,
        )
        return None
