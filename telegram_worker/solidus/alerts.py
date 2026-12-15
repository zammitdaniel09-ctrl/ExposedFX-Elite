"""Owner alerts for Solidus failures: a short plain message to the worker's own Saved Messages ("me").

notify(client, log, key, text) sends at most once per key per WINDOW_SECONDS (12 hours). The time is written
to DATA_DIR/solidus_alerts_v1.json before the send, so a crash or restart never repeats an alert, and an
in-memory copy keeps that rule even when the file cannot be written. Nothing here raises: every failure is
logged with a [SOLIDUS ALERT ...] tag and notify returns False. The text names what failed, never a secret.

Callers on the relay path use notify_soon, which runs notify in its own task so an alert never holds the relay
lock or delays a post.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional, Union

STATE_FILE = "solidus_alerts_v1.json"
WINDOW_SECONDS = 12 * 3600
SEND_TIMEOUT_SECONDS = 15.0
MAX_TEXT = 900
PREFIX = "Solidus alert: "

_DATA_DIR: Optional[Path] = None
_SENT: dict[tuple[str, str], float] = {}  # (state file, key) -> last alert time, when the file is unusable
_TASKS: set[asyncio.Task[Any]] = set()


def configure(data_dir: Union[str, Path, None]) -> None:
    """Where the state file lives (main.start passes the worker's DATA_DIR)."""
    global _DATA_DIR
    _DATA_DIR = Path(data_dir) if data_dir is not None else None


def state_path(data_dir: Union[str, Path, None] = None) -> Path:
    base = Path(data_dir) if data_dir is not None else _DATA_DIR
    if base is None:
        base = Path(os.environ.get("DATA_DIR") or "./data")
    return base / STATE_FILE


def _emit(log: Any, level: str, message: str) -> None:
    try:
        method = getattr(log, level, None)
        if callable(method):
            method(message)
        else:
            logging.getLogger("solidus").warning(message)
    except Exception:
        pass


def _load(path: Path) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        sent = raw.get("sent") if isinstance(raw, dict) else None
        return {str(k): float(v) for k, v in (sent or {}).items()}
    except Exception:
        return {}


def _save(path: Path, sent: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "sent": sent}, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _claim(key: str, now: float, path: Path, log: Any) -> bool:
    """True when this key may alert now; records the time first (at most once per window)."""
    sent = _load(path)
    sent = {k: v for k, v in sent.items() if now - v < WINDOW_SECONDS}  # drop old keys
    memo = (str(path), key)
    last = max(sent.get(key, 0.0), _SENT.get(memo, 0.0))
    if last and now - last < WINDOW_SECONDS:
        return False
    sent[key] = now
    _SENT[memo] = now
    try:
        _save(path, sent)
    except Exception as exc:
        _emit(log, "warning", f"[SOLIDUS ALERT STATE FAILED] key={key} {type(exc).__name__}: {exc}")
    return True


async def notify(
    client: Any,
    log: Any,
    key: str,
    text: str,
    *,
    data_dir: Union[str, Path, None] = None,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Send `text` to the worker's Saved Messages once per key per 12 hours. True if it was sent."""
    try:
        if client is None:
            _emit(log, "warning", f"[SOLIDUS ALERT SKIPPED] key={key} reason=no_client")
            return False
        if not _claim(str(key), float(clock()), state_path(data_dir), log):
            _emit(log, "info", f"[SOLIDUS ALERT SUPPRESSED] key={key} window={WINDOW_SECONDS}s")
            return False
        body = (PREFIX + str(text)).strip()[:MAX_TEXT]
        await asyncio.wait_for(
            client.send_message("me", body, parse_mode=None, link_preview=False), SEND_TIMEOUT_SECONDS
        )
        _emit(log, "warning", f"[SOLIDUS ALERT SENT] key={key}")
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _emit(log, "warning", f"[SOLIDUS ALERT FAILED] key={key} {type(exc).__name__}: {exc}")
        return False


def notify_soon(client: Any, log: Any, key: str, text: str, **kwargs: Any) -> Optional[asyncio.Task[Any]]:
    """notify() in its own task (needs a running loop). Never raises; None when it could not start."""
    try:
        task = asyncio.get_running_loop().create_task(notify(client, log, key, text, **kwargs))
    except Exception as exc:
        _emit(log, "warning", f"[SOLIDUS ALERT FAILED] key={key} {type(exc).__name__}: {exc}")
        return None
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def drain(timeout: float = 5.0) -> None:
    """Wait for alerts still being sent (tests and an orderly stop)."""
    pending = [task for task in list(_TASKS) if not task.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)
