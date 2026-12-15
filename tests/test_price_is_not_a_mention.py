"""Elite Circle writes prices as "@3757" and Telegram marks them as mentions (15 Dec 2026).

A username is never only digits, so a price must not trip the @mention filter, on new posts or edits."""

import ast
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from telethon.helpers import add_surrogate
from telethon.tl.types import MessageEntityMention, MessageEntityUrl

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import route_table
from telegram_worker.engine.model import Route
from telegram_worker.engine.rules import Rules, has_mention_entity

SIGNAL = "🔥GOLD SELL NOW\n@3757\n\nTP:3745\nTP:3725\n\nSL:3770"
CHAIN = ("Elite Circle To Relay7250", "Owner Relay7250 To VIP12161", "Owner VIP12161 To 5980 Topic6")


def message(text, *marked, entity=MessageEntityMention):
    wide = add_surrogate(text)  # Telegram counts an emoji as two
    entities = [entity(wide.index(part), len(part)) for part in marked]
    return SimpleNamespace(
        id=1,
        message=text,
        raw_text=text,
        text=text,
        entities=entities,
        media=None,
        fwd_from=None,
        sender_id=None,
        from_id=None,
    )


def worker_filter(file):
    """The @username check the worker runs on edits, as written in its file."""
    tree = ast.parse((ROOT / "telegram_worker" / file).read_text(encoding="utf-8"))
    first = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "has_username_mention")
    regex = next(
        n
        for n in tree.body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "USERNAME_HANDLE_RE"
    )
    ns = {
        "re": __import__("re"),
        "FILTER_USERNAME_MENTIONS": True,
        "has_mention_entity": has_mention_entity,
        "text_of": lambda m: m.message,
    }
    exec(compile(ast.Module(body=[regex, first], type_ignores=[]), file, "exec"), ns)
    return ns["has_username_mention"]


class PriceTests(unittest.TestCase):
    blocked = (
        message("Join @GoldSniperFX11", "@GoldSniperFX11"),
        message("Join @GoldSniperFX11"),  # not marked by Telegram
        message("SELL @3757, ask @pit", "@3757", "@pit"),  # a price and a short username
        message("Ask @3757team", "@3757team"),
    )

    def test_a_signal_with_at_prices_passes_every_step_to_topic_6(self):
        for name in CHAIN:
            route = Route.from_legacy(route_table.one(name).as_dict())
            self.assertIsNone(Rules().skip_reason([message(SIGNAL, "@3757")], route), name)

    def test_usernames_and_links_are_still_blocked(self):
        route = Route.from_legacy(route_table.one(CHAIN[0]).as_dict())
        link = message("https://vm.tiktok.com/x", "https://vm.tiktok.com/x", entity=MessageEntityUrl)
        for post in (*self.blocked, link):
            self.assertEqual(Rules().skip_reason([post], route), "mention_or_link", post.message)

    def test_both_workers_use_the_same_rule_for_edits(self):
        for file in ("worker_fixed.py", "alt_worker_legacy.py"):
            check = worker_filter(file)
            self.assertFalse(check(message(SIGNAL, "@3757")), file)
            for post in self.blocked:
                self.assertTrue(check(post), (file, post.message))


if __name__ == "__main__":
    unittest.main()
