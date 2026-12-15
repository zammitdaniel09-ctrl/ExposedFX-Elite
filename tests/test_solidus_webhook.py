"""Direct TradingView intake (telegram_worker/solidus/webhook.py) over a real local socket, offline."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_solidus_formatter import PINE  # noqa: E402

from telegram_worker.solidus import formatter, ledger, relay, webhook  # noqa: E402

LOG = logging.getLogger("test.solidus.webhook")
IP = "52.89.214.238"


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.fail = 0

    async def get_entity(self, chat: int) -> Any:
        return SimpleNamespace(title="Solidus")

    async def send_message(self, chat: int, text: str, **kwargs: Any) -> Any:
        if self.fail:
            self.fail -= 1
            raise OSError("offline")
        self.sent.append((text, kwargs.get("reply_to")))
        return SimpleNamespace(id=100 + len(self.sent))


async def post(
    port: int, body: bytes, ip: str | None = IP, start: str = "POST /solidus/alert HTTP/1.1"
) -> int:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    head = f"{start}\r\nHost: x\r\nContent-Length: {len(body)}\r\n"
    head += f"X-Real-IP: {ip}\r\n" if ip else ""
    writer.write(head.encode() + b"\r\n" + body)
    line = await reader.readline()
    writer.close()
    return int(line.split()[1])


class WebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def receiver(self, handled: list[Any]) -> webhook.Receiver:
        async def handle(message: Any) -> None:
            handled.append(message)

        inbox = webhook.open_inbox(self.dir)
        self.addCleanup(inbox.close)
        return webhook.Receiver(inbox, handle, formatter.parse_alert, LOG)

    def run_requests(self, requests: Any) -> tuple[list[int], list[Any]]:
        handled: list[Any] = []

        async def scenario() -> list[int]:
            server = await webhook.listen(self.receiver(handled), 0, "127.0.0.1")
            port = server.sockets[0].getsockname()[1]
            codes = [await post(port, *args) for args in requests]
            await asyncio.sleep(0.05)
            server.close()
            return codes

        return asyncio.run(scenario()), handled

    def test_only_tradingview_and_only_engine_alerts(self) -> None:
        good = PINE["signal"].encode()
        requests: list[Any] = [(good, ip) for ip in webhook.TRADINGVIEW_IPS]
        requests += [
            (good, "8.8.8.8"),
            (good, None),
            (good, f"{IP}, 8.8.8.8"),
            (good, "8.8.8.8\r\nX-Real-IP: " + IP),
        ]
        requests += [(b"hello", IP), (b"\xff\xfe", IP), (b"", IP), (b"x" * 5000, IP)]
        requests += [
            (good, IP, "GET /solidus/alert HTTP/1.1"),
            (good, IP, "POST / HTTP/1.1"),
            (good, IP, "junk"),
        ]
        codes, handled = self.run_requests(requests)
        self.assertEqual(codes, [200] * 4 + [403] * 4 + [400] * 4 + [404, 404, 400])
        self.assertEqual([m.message for m in handled], [PINE["signal"]] * 4)

    def test_inbox_survives_a_reopen_and_reads_like_telegram(self) -> None:
        first = webhook.open_inbox(self.dir)
        ids = [first.add(text).id for text in ("a", "b", "c")]
        first.close()
        again = webhook.open_inbox(self.dir)
        self.addCleanup(again.close)
        page = asyncio.run(again.get_messages(0, min_id=ids[0], reverse=True, limit=50))
        self.assertEqual([m.message for m in page], ["b", "c"])
        newest = asyncio.run(again.get_messages(0, limit=1))
        self.assertEqual((newest[0].message, newest[0].date.tzinfo is not None), ("c", True))

    def test_signal_then_fill_post_once_and_a_failed_send_is_retried(self) -> None:
        client = FakeClient()
        client.fail = 1  # the first send of the signal fails; the catch-up must post it
        owner = SimpleNamespace(client=client, DATA_DIR=self.dir, EMOJI_REGISTRY=None)
        book = ledger.Ledger(self.dir / "l.sqlite3")
        ports: list[int] = []
        listen = webhook.listen

        async def local_listen(receiver: Any, port: int) -> Any:
            server = await listen(receiver, 0, "127.0.0.1")
            ports.append(server.sockets[0].getsockname()[1])
            return server

        async def scenario() -> None:
            task = asyncio.create_task(relay.run_relay(owner, LOG, book))
            while not ports:
                await asyncio.sleep(0.01)
            for key in ("signal", "signal", "fill"):  # TradingView repeating itself posts nothing twice
                self.assertEqual(await post(ports[0], PINE[key].encode()), 200)
                await asyncio.sleep(0.3)
            await asyncio.sleep(0.5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        env = {"SOLIDUS_WEBHOOK": "1", "SOLIDUS_SOURCE_CHAT": ""}
        with (
            patch.dict(os.environ, env),
            patch.object(webhook, "listen", local_listen),
            patch.object(relay, "CHART_MODULE", "missing_chart_module"),
            patch.object(relay.config, "CATCHUP_SECONDS", 0.1),
        ):
            asyncio.run(scenario())
        book.db.close()
        self.assertEqual(len(client.sent), 2)
        self.assertIn("XAUUSD SELL LIMIT", client.sent[0][0])
        self.assertIn("ZONE TRIGGERED", client.sent[1][0])
        self.assertEqual(client.sent[1][1], 101)  # the fill replies under the signal


if __name__ == "__main__":
    unittest.main()
