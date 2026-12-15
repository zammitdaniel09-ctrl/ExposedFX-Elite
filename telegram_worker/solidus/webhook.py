"""Direct TradingView intake: alerts arrive over HTTP, no bot, token or intake chat.

POST /solidus/alert with the raw alert text (what the indicator's alert() sends). A request is taken only when
- its X-Real-IP (set by Railway's edge) is one of the four addresses TradingView publishes for webhooks
  (tradingview.com/support/solutions/43000529348, read 15 Dec 2026), and
- the body is a valid Solidus engine alert (formatter.parse_alert).
Everything else gets a 4xx and is not stored. An accepted alert is written to DATA_DIR/solidus_inbox.sqlite3
before the 200 goes out (TradingView waits 3 seconds at most), then handled by the normal relay. Inbox has the
get_messages() shape the relay's catch-up reads, so an alert whose post failed, or that was stored just before
a restart, is retried exactly like an intake chat message. An alert sent while the worker is down is lost.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional

INBOX_FILENAME = "solidus_inbox.sqlite3"
PATH = "/solidus/alert"
TRADINGVIEW_IPS = frozenset({"52.89.214.238", "34.212.75.30", "54.218.53.128", "52.32.178.7"})
MAX_HEAD = 8192
MAX_BODY = 4096
READ_TIMEOUT = 2.0
MAX_CONNECTIONS = 20
KEEP_SECONDS = 30 * 86400
REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 500: "Internal Server Error"}


class Inbox:
    """Accepted alerts with increasing ids, on disk."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), timeout=1.0, check_same_thread=False, isolation_level=None)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,"
            " text TEXT NOT NULL)"
        )

    @staticmethod
    def _message(row: tuple[int, float, str]) -> Any:
        return SimpleNamespace(
            id=row[0], message=row[2], date=dt.datetime.fromtimestamp(row[1], dt.timezone.utc)
        )

    def add(self, text: str) -> Any:
        now = self.clock()
        with self._lock:
            self.db.execute("DELETE FROM alerts WHERE at < ?", (now - KEEP_SECONDS,))
            row_id = self.db.execute("INSERT INTO alerts (at, text) VALUES (?, ?)", (now, text)).lastrowid
        return self._message((int(row_id or 0), now, text))

    def _read(self, min_id: int, limit: int, newest: bool) -> list[Any]:
        order = "DESC" if newest else "ASC"
        with self._lock:
            rows = self.db.execute(
                f"SELECT id, at, text FROM alerts WHERE id > ? ORDER BY id {order} LIMIT ?", (min_id, limit)
            ).fetchall()
        return [self._message(row) for row in rows]

    async def get_messages(
        self, _chat: Any, *, limit: int = 1, min_id: int = 0, reverse: bool = False
    ) -> list[Any]:
        """The part of TelegramClient.get_messages the relay's catch-up uses."""
        return await asyncio.to_thread(self._read, int(min_id), int(limit), not reverse)

    def close(self) -> None:
        with self._lock:
            self.db.close()


class Receiver:
    """One request per connection; `handle` runs in the background after the alert is stored."""

    def __init__(
        self,
        inbox: Inbox,
        handle: Callable[[Any], Awaitable[Any]],
        parse: Callable[[str], Any],
        log: logging.Logger,
    ) -> None:
        self.inbox = inbox
        self.handle = handle
        self.parse = parse
        self.log = log
        self.tasks: set[asyncio.Task[Any]] = set()
        self.open = 0

    async def connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.open += 1
        try:
            if self.open <= MAX_CONNECTIONS:
                status = await self._respond(reader)
                writer.write(
                    f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
                )
                await asyncio.wait_for(writer.drain(), READ_TIMEOUT)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            self.open -= 1
            writer.close()

    async def _respond(self, reader: asyncio.StreamReader) -> int:
        try:
            return await self._request(reader)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            return 400
        except Exception as exc:
            self.log.error("[SOLIDUS WEBHOOK FAILED] %s: %s", type(exc).__name__, exc)
            return 500

    async def _request(self, reader: asyncio.StreamReader) -> int:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT)
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        if method != "POST" or target != PATH:
            return 404
        pairs = [line.partition(":") for line in lines[1:] if line]
        headers = [(name.strip().lower(), value.strip()) for name, _, value in pairs]
        addresses = [value for name, value in headers if name == "x-real-ip"]
        if len(addresses) != 1 or addresses[0] not in TRADINGVIEW_IPS:
            self.log.warning("[SOLIDUS WEBHOOK REFUSED] reason=sender")
            return 403
        length = int(dict(headers).get("content-length", "0"))
        if not 0 < length <= MAX_BODY:
            return 400
        text = (await asyncio.wait_for(reader.readexactly(length), READ_TIMEOUT)).decode("utf-8")
        if self.parse(text) is None:
            self.log.warning("[SOLIDUS WEBHOOK REFUSED] reason=not_an_alert bytes=%s", length)
            return 400
        message = await asyncio.to_thread(self.inbox.add, text)
        self.log.warning("[SOLIDUS WEBHOOK ALERT] inbox_id=%s bytes=%s", message.id, length)
        task = asyncio.create_task(self._run(message))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return 200

    async def _run(self, message: Any) -> None:
        try:
            await self.handle(message)
        except Exception as exc:  # the catch-up pass retries it
            self.log.warning("[SOLIDUS LIVE FAILED] inbox_id=%s %s: %s", message.id, type(exc).__name__, exc)


async def listen(receiver: Receiver, port: int, host: str = "0.0.0.0") -> asyncio.Server:
    return await asyncio.start_server(receiver.connection, host, port, limit=MAX_HEAD)


def open_inbox(directory: Path, clock: Optional[Callable[[], float]] = None) -> Inbox:
    return Inbox(directory / INBOX_FILENAME, clock or time.time)
