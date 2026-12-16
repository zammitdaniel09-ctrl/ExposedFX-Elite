"""The worker for one extra account (MALTA, 16 Dec 2026), against a fake Telegram client."""

import asyncio
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from telethon.tl.types import MessageEntityUrl

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import account_worker, owner_forwarding_policy, route_table
from telegram_worker.account_worker import AccountWorker, Settings

SOURCE, FORUM, DEST, TOPIC = -100111, -100222, -100333, 40
WHOLE = dict(name="Whole", source_chat=SOURCE, source_topic=None, dest_chat=DEST, dest_topic=TOPIC)
ONE_TOPIC = dict(name="One topic", source_chat=FORUM, source_topic=7, dest_chat=DEST, dest_topic=TOPIC)
ME = SimpleNamespace(id=555)


CATCH_UP = {**WHOLE, "after_id": 2}


def reply_to(parent, top=None):
    return parent and SimpleNamespace(reply_to_msg_id=parent, reply_to_top_id=top)


def post(mid, text, parent=None, top=None, link=None):
    return SimpleNamespace(
        id=mid,
        message=text,
        raw_text=text,
        text=text,
        entities=[MessageEntityUrl(text.index(link), len(link))] if link else [],
        media=None,
        grouped_id=None,
        reply_to=reply_to(parent, top),
        reply_to_msg_id=parent,
        fwd_from=None,
        sender_id=None,
        from_id=None,
        date=datetime.now(timezone.utc),
    )


class Telegram:
    def __init__(self, me=ME, authorized=True):
        self.me, self.authorized = me, authorized
        self.chats = {SOURCE: {}, FORUM: {}, DEST: {}}
        self.handlers, self.next_id = [], 1000

    async def _call(self, *args, **kwargs):
        raise AssertionError("the fake never reaches the network")

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return self.me

    async def get_dialogs(self, limit=None):
        return [1, 2, 3]

    def add_event_handler(self, handler, event):
        self.handlers.append((handler, type(event).__name__))

    async def get_messages(self, chat, ids=None, limit=None, min_id=0, reverse=False, reply_to=None):
        have = self.chats[chat]
        if isinstance(ids, int):
            return have.get(ids)
        if ids is not None:
            return [have.get(i) for i in ids]
        found = sorted((m for m in have.values() if m.id > min_id), key=lambda m: m.id, reverse=not reverse)
        return found[:limit]

    async def send_message(self, chat, text, reply_to=None, **kwargs):
        self.next_id += 1
        copy = post(self.next_id, text, parent=reply_to, top=None if reply_to == TOPIC else TOPIC)
        self.chats[chat][copy.id] = copy
        return copy

    async def edit_message(self, chat, mid, text, **kwargs):
        self.chats[chat][mid].message = text

    async def delete_messages(self, chat, ids):
        for one in ids:
            del self.chats[chat][one]

    def texts(self):
        return [m.message for _, m in sorted(self.chats[DEST].items())]


class AccountWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        policy = owner_forwarding_policy
        policy._RUNTIME, policy._PATH = None, None
        self.addCleanup(lambda: (setattr(policy, "_RUNTIME", None), setattr(policy, "_PATH", None)))
        hook = patch.object(account_worker, "register_shutdown_hook")
        hook.start()
        self.addCleanup(hook.stop)
        signals = patch("telegram_worker.state_store.SQLiteMap.snapshot_on_exit")
        signals.start()
        self.addCleanup(signals.stop)
        self.telegram = Telegram()

    def worker(self, *routes):
        worker = AccountWorker("MALTA", self.telegram, Path(self.tmp.name), routes)
        self.addCleanup(worker.message_map.close)
        return worker

    async def running(self, *routes):
        worker = self.worker(*routes)
        await worker.connect(ME.id)
        worker.start_routes()
        for task in worker.intake.tasks + worker.background:
            self.addCleanup(task.cancel)
        for _ in range(200):
            if len(worker.intake.sources) == len(worker.intake.groups):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return worker

    async def arrive(self, worker, chat, message):
        self.telegram.chats[chat][message.id] = message
        await worker.intake.on_message(SimpleNamespace(chat_id=chat, message=message))
        for source in worker.intake.sources.values():
            await asyncio.wait_for(source.queue.join(), 5)

    def test_settings_come_from_the_service_and_never_show_the_login(self):
        env = dict(ACCOUNT_NAME="malta", API_ID="1", API_HASH="h", ACCOUNT_SESSION_STRING=" s3cret\n")
        settings = Settings.from_env({**env, "ACCOUNT_USER_ID": "555", "DATA_DIR": "/data-malta"})
        self.assertEqual((settings.name, settings.session, settings.user_id), ("MALTA", "s3cret", 555))
        self.assertNotIn("s3cret", f"{settings} {settings!r}")
        waiting = Settings.from_env({k: v for k, v in env.items() if k != "ACCOUNT_SESSION_STRING"})
        self.assertEqual((waiting.session, waiting.user_id), ("", 0))

    async def test_without_a_login_the_service_waits_and_never_opens_telegram(self):
        env = dict(ACCOUNT_NAME="MALTA", API_ID="1", API_HASH="h", DATA_DIR=self.tmp.name)
        with patch.dict("os.environ", env, clear=True), patch.object(
            account_worker, "TelegramClient"
        ) as client, patch("telegram_worker.log_setup.configure_logging"):
            with self.assertLogs(account_worker.log, "WARNING") as logs:
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(account_worker.main(), 0.1)
        client.assert_not_called()
        self.assertIn("[ACCOUNT NOT LOGGED IN] MALTA", logs.output[0])

    async def test_a_dead_login_or_another_account_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "WRONG TELEGRAM ACCOUNT"):
            await self.worker().connect(556)
        self.telegram.authorized = False
        with self.assertRaisesRegex(RuntimeError, "logged out"):
            await self.worker().connect(ME.id)

    async def test_with_no_routes_it_only_stays_online(self):
        worker = self.worker()
        with self.assertLogs(account_worker.log, "WARNING") as logs:
            self.assertIs(await worker.connect(ME.id), ME)
        worker.start_routes()
        self.assertEqual((self.telegram.handlers, worker.intake, worker.background), ([], None, []))
        self.assertIn("[ACCOUNT READY] MALTA user_id=555 chats=3 routes=[]", logs.output[0])

    async def test_posts_replies_edits_and_deletions_reach_the_copy(self):
        self.telegram.chats[SOURCE][1] = post(1, "old signal")
        worker = await self.running(WHOLE)
        self.assertEqual(self.telegram.texts(), [], "no history is copied")
        self.assertEqual(
            [n for _, n in self.telegram.handlers], ["MessageEdited", "MessageDeleted", "NewMessage"]
        )
        await self.arrive(worker, SOURCE, post(2, "GOLD BUY NOW"))
        await self.arrive(worker, SOURCE, post(3, "TP1 HIT", parent=2))
        link = post(4, "join t.me/other", link="t.me/other")
        await self.arrive(worker, SOURCE, link)
        self.assertEqual(self.telegram.texts(), ["GOLD BUY NOW", "TP1 HIT"], "links are filtered as on MAIN")
        signal, update = sorted(self.telegram.chats[DEST])
        self.assertEqual(self.telegram.chats[DEST][signal].reply_to_msg_id, TOPIC)
        self.assertEqual(self.telegram.chats[DEST][update].reply_to_msg_id, signal)

        await worker.on_edit(SimpleNamespace(chat_id=SOURCE, message=post(2, "GOLD BUY NOW SL 4100")))
        await worker.on_edit(
            SimpleNamespace(chat_id=SOURCE, message=post(3, "see t.me/other", link="t.me/other"))
        )
        self.assertEqual(self.telegram.texts(), ["GOLD BUY NOW SL 4100", "TP1 HIT"], "no edit adds a link")
        await worker.on_delete(SimpleNamespace(chat_id=SOURCE, deleted_ids=[3]))
        self.assertEqual(self.telegram.texts(), ["GOLD BUY NOW SL 4100"])

    async def test_a_restart_sends_what_was_missed_once(self):
        worker = await self.running(WHOLE)
        await self.arrive(worker, SOURCE, post(2, "first"))
        for task in worker.intake.tasks:
            task.cancel()
        self.telegram.chats[SOURCE][3] = post(3, "posted while it was down")
        again = await self.running(WHOLE)
        await self.arrive(again, SOURCE, self.telegram.chats[SOURCE][3])
        self.assertEqual(self.telegram.texts(), ["first", "posted while it was down"])

    def days_old(self, *ids):
        for mid in ids:
            self.telegram.chats[SOURCE][mid] = old = post(mid, f"post {mid}", parent=3 if mid == 5 else None)
            old.date -= timedelta(days=2)

    async def settled(self, worker, count):
        for _ in range(300):
            if len(self.telegram.texts()) >= count and not worker.catch_up.running((SOURCE, None)):
                break
            await asyncio.sleep(0.01)

    async def test_a_new_route_catches_up_after_the_given_post_then_drops_stale_posts_again(self):
        self.days_old(1, 2, 3, 4, 5)
        with patch.object(account_worker, "CATCH_UP_SECONDS", 0.01):
            worker = await self.running(CATCH_UP)
            await self.arrive(worker, SOURCE, post(6, "live"))
            await self.settled(worker, 4)
        self.assertEqual(self.telegram.texts(), ["post 3", "post 4", "post 5", "live"])
        third, _, fifth, _ = sorted(self.telegram.chats[DEST])
        self.assertEqual(self.telegram.chats[DEST][fifth].reply_to_msg_id, third)
        self.days_old(7)
        await self.arrive(worker, SOURCE, self.telegram.chats[SOURCE][7])
        self.assertIn("post 7", self.telegram.texts(), "waited in the queue behind the catch-up")
        entry = worker.catch_up.state[str((SOURCE, None))]
        self.assertEqual((entry["after"], entry["until"]), (2, 5))
        entry["done"] -= account_worker.STALE_SECONDS
        self.days_old(8)
        await self.arrive(worker, SOURCE, self.telegram.chats[SOURCE][8])
        self.assertNotIn("post 8", self.telegram.texts(), "the usual 10-minute rule is back")

    async def test_a_restart_in_the_middle_of_the_catch_up_carries_on_without_duplicates(self):
        self.days_old(1, 2, 3, 4, 5)
        with patch.object(account_worker, "CATCH_UP_SECONDS", 0.15):
            worker = await self.running(CATCH_UP)
            for _ in range(200):
                if self.telegram.texts():
                    break
                await asyncio.sleep(0.01)
            for task in worker.intake.tasks:
                task.cancel()
        self.assertEqual(self.telegram.texts(), ["post 3"])
        with patch.object(account_worker, "CATCH_UP_SECONDS", 0):
            again = await self.running(CATCH_UP)
            await self.settled(again, 3)
        self.assertEqual(self.telegram.texts(), ["post 3", "post 4", "post 5"])
        self.assertFalse(again.catch_up.running((SOURCE, None)))

    async def test_only_the_routes_own_topic_is_copied(self):
        worker = await self.running(ONE_TOPIC)
        await self.arrive(worker, FORUM, post(10, "in topic 7", parent=7))
        await self.arrive(worker, FORUM, post(11, "reply in topic 7", parent=10, top=7))
        await self.arrive(worker, FORUM, post(12, "topic 8", parent=8))
        await self.arrive(worker, FORUM, post(13, "General"))
        self.assertEqual(self.telegram.texts(), ["in topic 7", "reply in topic 7"])

    async def test_an_album_copy_is_remembered_as_a_list_and_errors_stay_inside(self):
        worker = self.worker(WHOLE)
        worker.remember_message(post(5, "album"), [post(51, ""), post(52, "")], WHOLE)
        worker.remember_message(post(6, "lost"), None, WHOLE)
        self.assertEqual(dict(worker.message_map.items()), {f"{SOURCE}:5:{DEST}:{TOPIC}": [51, 52]})
        with self.assertLogs(account_worker.log, "ERROR") as logs:
            await worker.on_edit(SimpleNamespace(chat_id=None, message=None))
            await worker.on_delete(SimpleNamespace(chat_id=SOURCE, deleted_ids=5))
        self.assertEqual(len(logs.output), 2)


if __name__ == "__main__":
    unittest.main()
