"""Solidus owner alerts (telegram_worker/solidus/alerts.py): Saved Messages, once per key per 12 hours,
state on disk, never raises. Fake client; no network."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
if not getattr(package, "__path__", None):
    package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker.solidus import alerts  # noqa: E402

LOG = logging.getLogger("solidus-alerts-test")


class Client:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[Any, str, dict[str, Any]]] = []
        self.fail = fail

    async def send_message(self, chat: Any, text: str, **kwargs: Any) -> SimpleNamespace:
        if self.fail:
            raise RuntimeError("SEND_FAILED")
        self.sent.append((chat, text, kwargs))
        return SimpleNamespace(id=len(self.sent))


class AlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.now = 1_800_000_000.0

    def notify(self, client: Any, key: str = "k", text: str = "something broke") -> bool:
        return asyncio.run(alerts.notify(client, LOG, key, text, data_dir=self.dir, clock=lambda: self.now))

    def test_sends_plain_text_to_saved_messages(self) -> None:
        client = Client()
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertTrue(self.notify(client, "relay", "the relay stopped"))
        chat, text, kwargs = client.sent[0]
        self.assertEqual(chat, "me")
        self.assertEqual(text, "Solidus alert: the relay stopped")
        self.assertEqual((kwargs["parse_mode"], kwargs["link_preview"]), (None, False))
        self.assertTrue(any("[SOLIDUS ALERT SENT] key=relay" in line for line in logs.output))

    def test_at_most_once_per_key_per_12_hours(self) -> None:
        client = Client()
        self.assertTrue(self.notify(client, "a"))
        self.now += alerts.WINDOW_SECONDS - 1
        self.assertFalse(self.notify(client, "a"))
        self.assertTrue(self.notify(client, "b"), "another key is not held back")
        self.now += 1
        self.assertTrue(self.notify(client, "a"))
        self.assertEqual([t for _, t, _ in client.sent].count("Solidus alert: something broke"), 3)

    def test_state_survives_a_restart_and_is_written_before_the_send(self) -> None:
        with self.assertLogs(LOG, "WARNING"):
            self.assertFalse(self.notify(Client(fail=True), "a"))  # the send fails, the claim stands
        state = json.loads((self.dir / alerts.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(state["sent"], {"a": self.now})
        alerts._SENT.clear()  # a restart: nothing in memory
        client = Client()
        self.assertFalse(self.notify(client, "a"))
        self.assertEqual(client.sent, [])

    def test_old_keys_are_dropped_from_the_file(self) -> None:
        self.notify(Client(), "old")
        self.now += alerts.WINDOW_SECONDS + 5
        self.notify(Client(), "new")
        state = json.loads((self.dir / alerts.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(set(state["sent"]), {"new"})

    def test_unwritable_state_still_sends_once(self) -> None:
        blocker = self.dir / "file"
        blocker.write_text("x", encoding="utf-8")
        client = Client()
        with self.assertLogs(LOG, "WARNING") as logs:
            first = asyncio.run(
                alerts.notify(client, LOG, "k", "t", data_dir=blocker, clock=lambda: self.now)
            )
            second = asyncio.run(
                alerts.notify(client, LOG, "k", "t", data_dir=blocker, clock=lambda: self.now)
            )
        self.assertEqual((first, second, len(client.sent)), (True, False, 1))
        self.assertTrue(any("[SOLIDUS ALERT STATE FAILED]" in line for line in logs.output))

    def test_never_raises(self) -> None:
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertFalse(self.notify(Client(fail=True), "x"))
            self.assertFalse(self.notify(None, "y"))
            self.assertFalse(self.notify(object(), "z"))  # no send_message at all
        self.assertTrue(any("[SOLIDUS ALERT FAILED] key=x" in line for line in logs.output))

    def test_long_text_is_cut(self) -> None:
        client = Client()
        self.notify(client, "k", "x" * 5000)
        self.assertEqual(len(client.sent[0][1]), alerts.MAX_TEXT)

    def test_notify_soon_runs_in_its_own_task(self) -> None:
        client = Client()

        async def scenario() -> None:
            task = alerts.notify_soon(client, LOG, "k", "t", data_dir=self.dir, clock=lambda: self.now)
            self.assertIsNotNone(task)
            self.assertEqual(client.sent, [], "not sent before the caller yields")
            await alerts.drain()

        with self.assertLogs(LOG, "WARNING"):
            asyncio.run(scenario())
        self.assertEqual(len(client.sent), 1)

    def test_notify_soon_without_a_loop_does_not_raise(self) -> None:
        with self.assertLogs(LOG, "WARNING") as logs:
            self.assertIsNone(alerts.notify_soon(Client(), LOG, "k", "t"))
        self.assertTrue(any("[SOLIDUS ALERT FAILED]" in line for line in logs.output))

    def test_configure_sets_the_state_folder(self) -> None:
        alerts.configure(self.dir)
        self.addCleanup(alerts.configure, None)
        self.assertEqual(alerts.state_path(), self.dir / alerts.STATE_FILE)


if __name__ == "__main__":
    unittest.main()
