"""A channel route that keeps its links and is seeded with its whole history once, then live. Its
example is the Solidus channel -> 5980 topic 8 route (15 to 17 Dec 2026, no longer in the table).

Runs the real planner, rules, deliverer and topic seed against a fake Telegram client."""

import ast
import asyncio
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon.tl.types import MessageEntityUrl, MessageMediaPhoto, MessageMediaWebPage, Photo

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import owner_forwarding_policy as policy
from telegram_worker import route_table
from telegram_worker.engine import topic_reset, topic_seed
from telegram_worker.engine.mirror import Mirror
from telegram_worker.engine.model import Send, Skip
from telegram_worker.engine.runtime import DeliveryEngine, engine_route

ROUTE = route_table.live(
    "Solidus Channel To 5980 Topic8", (-1005611057340, None), (route_table.GROUP_5980, 8), keep_links=True
).as_dict()
SLAYERS = route_table.one("Private Live 3838973021 To 10877").as_dict()
SOURCE, GROUP, TOPIC = ROUTE["source_chat"], ROUTE["dest_chat"], ROUTE["dest_topic"]
TREE = ast.parse((ROOT / "telegram_worker/worker_fixed.py").read_text(encoding="utf-8"))
START = datetime(2026, 12, 14, 22, 51, tzinfo=timezone.utc)
BRAND = "t.me/SolidusEngine"


def worker_functions(*names, **ns):
    nodes = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "worker_fixed.py", "exec"), ns)
    return ns


def post(mid, text, reply_to=None, photo=False, media=None):
    body = f"{text}\n\n{BRAND}"
    if photo:
        media = MessageMediaPhoto(
            photo=Photo(id=mid, access_hash=1, file_reference=b"", date=None, sizes=[], dc_id=1)
        )
    return SimpleNamespace(
        id=mid,
        message=body,
        raw_text=body,
        text=body,
        entities=[MessageEntityUrl(len(text) + 2, len(BRAND))],
        media=media,
        grouped_id=None,
        reply_to=SimpleNamespace(reply_to_msg_id=reply_to, reply_to_top_id=None) if reply_to else None,
        reply_to_msg_id=reply_to,
        fwd_from=None,
        sender_id=SOURCE,
        from_id=None,
        date=START + timedelta(minutes=mid),
    )


CREATED = SimpleNamespace(
    id=1,
    message="",
    raw_text="",
    text="",
    entities=[],
    media=None,
    grouped_id=None,
    reply_to=None,
    date=START,
)


class Telegram:
    """The sender channel and the receiver group, in memory."""

    def __init__(self, source):
        self.source = list(source)
        old = [
            (9, 8),
            (231, 8),
            (300, 6),
            (301, None),
        ]  # two posts in topic 8, one in topic 6, one in General
        self.group = {
            i: SimpleNamespace(id=i, reply_to=t and SimpleNamespace(reply_to_msg_id=t, reply_to_top_id=None))
            for i, t in old
        }
        self.sent, self.edits = [], []
        self.die_after = None

    def is_connected(self):
        return True

    async def iter_messages(self, chat, limit=None, reply_to=None):
        pool = self.source if chat == SOURCE else list(self.group.values())
        for message in sorted(pool, key=lambda m: -m.id)[:limit]:
            yield message

    async def delete_messages(self, chat, ids):
        assert chat == GROUP, "nothing is ever deleted in the sender"
        for one in ids:
            del self.group[one]

    def _add(self, chat, text, media, kwargs):
        if self.die_after is not None and len(self.sent) >= self.die_after:
            raise asyncio.CancelledError  # the container stops here
        assert chat == GROUP
        new = 1000 + len(self.sent)
        reply = kwargs["reply_to"]
        self.sent.append((new, text, reply, kwargs.get("link_preview")))
        message = SimpleNamespace(id=new, message=text, raw_text=text, text=text, media=media)
        message.reply_to = SimpleNamespace(
            reply_to_msg_id=reply, reply_to_top_id=None if reply == TOPIC else TOPIC
        )
        self.group[new] = message
        return message

    async def send_message(self, chat, text, **kwargs):
        return self._add(chat, text, None, kwargs)

    async def send_file(self, chat, file, **kwargs):
        return self._add(chat, kwargs["caption"], file, kwargs)

    async def edit_message(self, chat, mid, text, **kwargs):
        self.edits.append((chat, mid, text, kwargs["link_preview"]))


class SolidusRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        policy._RUNTIME, policy._PATH = None, None
        policy.configure(self.tmp.name)
        self.addCleanup(lambda: (setattr(policy, "_RUNTIME", None), setattr(policy, "_PATH", None)))
        self.source = [
            CREATED,
            post(3, "Engine history"),
            post(4, "BUY LIMIT", photo=True),
            post(5, "ZONE TRIGGERED", reply_to=4),
            post(6, "SL HIT", reply_to=4),
            post(7, "SELL LIMIT", photo=True),
            post(8, "TP1 HIT", reply_to=7),
        ]
        self.telegram = Telegram(self.source)
        self.map = {}
        self.start()

    def start(self):
        """A worker start: everything new except the map and the files on the volume."""
        ns = worker_functions(
            "map_key",
            "remember_message",
            "mapped_ids_from_value",
            "existing_destination_ids",
            message_map=self.map,
            save_map=lambda: None,
        )
        self.worker = SimpleNamespace(
            client=self.telegram,
            message_map=self.map,
            DATA_DIR=self.tmp.name,
            EMOJI_REGISTRY=None,
            remember_message=ns["remember_message"],
            save_map=lambda: None,
        )
        self.engine = DeliveryEngine(self.worker)
        self.gate = asyncio.Event()

    def pending(self, route, unit):
        return isinstance(self.engine.planner.plan(engine_route(route), unit, route, check_ledger=True), Send)

    async def seed(self):
        async def no_sleep(seconds):
            pass

        async def deliver(route, unit):
            return await self.engine.deliver(route, unit, live=True)

        return await topic_seed.clear_then_seed(
            self.telegram, ROUTE, 500, self.tmp.name, deliver, self.pending, self.gate, no_sleep
        )

    def copies(self):
        return [text.split("\n")[0] for _, text, _, _ in self.telegram.sent]

    ORDER = ["Engine history", "BUY LIMIT", "ZONE TRIGGERED", "SL HIT", "SELL LIMIT", "TP1 HIT"]

    def test_only_this_route_lets_the_channel_link_through(self):
        unit = [self.source[1]]
        self.assertIsInstance(self.engine.planner.plan(engine_route(ROUTE), unit, ROUTE), Send)
        self.assertEqual(
            self.engine.planner.plan(engine_route(SLAYERS), unit, SLAYERS), Skip("mention_or_link")
        )

    async def test_whole_history_replaces_topic_8_in_order_with_replies_and_no_preview_cards(self):
        result = await self.seed()
        self.assertEqual((result["selected"], result["handled"], result["failed"]), (6, 6, []))
        self.assertEqual(self.copies(), self.ORDER)
        self.assertEqual([r for _, _, r, _ in self.telegram.sent], [8, 8, 1001, 1001, 8, 1004])
        self.assertTrue(all(BRAND in text for _, text, _, _ in self.telegram.sent))
        self.assertNotIn(True, [preview for *_, preview in self.telegram.sent])
        self.assertEqual(
            sorted(self.telegram.group), [300, 301, *range(1000, 1006)], "other topics untouched"
        )
        self.assertEqual(len(self.telegram.source), 7)

    async def test_a_restart_in_the_middle_continues_without_duplicates(self):
        self.telegram.die_after = 3
        with self.assertRaises(asyncio.CancelledError):
            await self.seed()
        self.assertEqual(len(self.telegram.sent), 3)
        self.telegram.die_after = None
        self.telegram.source.append(post(9, "TP2 HIT", reply_to=7))  # posted while the worker was down
        self.start()
        await self.seed()
        self.assertEqual(self.copies(), [*self.ORDER, "TP2 HIT"])
        self.start()
        self.assertIsNone(await self.seed(), "a later start neither clears nor seeds again")
        self.assertEqual(len(self.telegram.sent), 7)
        self.assertTrue(topic_reset.state_path(self.tmp.name, GROUP, TOPIC).exists())

    async def test_a_post_made_during_the_seed_goes_out_once_after_it(self):
        await self.seed()
        self.assertTrue(self.gate.is_set())
        live = post(9, "TP2 HIT", reply_to=7)
        for unit in ([self.source[-1]], [live], [live]):  # the intake may also see a post the seed sent
            self.assertTrue(await self.engine.deliver(ROUTE, unit, live=True))
        self.assertEqual(self.copies(), [*self.ORDER, "TP2 HIT"])
        self.assertEqual(self.telegram.sent[-1][2], 1004, "a reply to the copied signal")

    async def test_a_source_post_with_a_preview_keeps_it_and_edits_match(self):
        shown = post(10, "Read this", media=MessageMediaWebPage(webpage=None))
        self.assertTrue(await self.engine.deliver(ROUTE, [shown], live=True))
        self.assertIs(self.telegram.sent[0][3], True)

        async def render(route, message):
            return message.message, message.entities

        mirror = Mirror("MAIN", self.telegram, self.map, render)
        self.assertTrue(await mirror.edit(ROUTE, shown))
        plain = post(11, "Plain")
        await self.engine.deliver(ROUTE, [plain], live=True)
        self.assertTrue(await mirror.edit(ROUTE, plain))
        self.assertEqual([edit[3] for edit in self.telegram.edits], [True, False])

    def test_edits_with_links_pass_only_for_the_solidus_channel(self):
        logged = []
        ns = worker_functions(
            "keeps_links",
            "edit_blocked",
            ROUTES=[ROUTE, SLAYERS],
            has_username_mention=lambda m: BRAND in m.message,
            log_username_filter_main=lambda *a, **k: logged.append(1),
            should_hard_block_sender=lambda *a: False,
            topic_of=lambda *a: None,
            is_promo_text=lambda *a: False,
            text_of=lambda m: m.message,
        )
        self.assertFalse(ns["edit_blocked"](SOURCE, self.source[1]))
        self.assertTrue(ns["edit_blocked"](SLAYERS["source_chat"], self.source[1]))
        self.assertFalse(ns["keeps_links"](-100123), "an unknown chat keeps the filter")
        self.assertEqual(len(logged), 1)


if __name__ == "__main__":
    unittest.main()
