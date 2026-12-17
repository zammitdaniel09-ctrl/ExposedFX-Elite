"""One typed route table for both workers (telegram_worker/route_table.py)."""

import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import route_table
from telegram_worker.route_table import RELAY, VIP, RouteSpec

VIP_RELAYS = [
    "Manjox To Relay10385",
    "Bolzegha To Relay10386",
    "XAUFX Premium To Relay10387",
    "Inner Circle To Relay10388",
    "Gotham FX To Relay10389",
    "SamGtrades To Relay10390",
    "Exclusive Market Wizards To Relay10391",
    "Exclusive Zones To Relay10392",
    "ELX Premium To Relay10479",
]


class TableTests(unittest.TestCase):
    def test_main_routes_are_the_live_and_history_lines(self):
        from telegram_worker.routes import ROUTES

        self.assertEqual(ROUTES, route_table.routes("MAIN", "intake", "owner"))
        self.assertEqual({r["path"] for r in ROUTES}, {"intake", "owner"})
        live = [r for r in ROUTES if r["path"] == "intake"]
        self.assertTrue(all(r["live_only"] and not r.get("owner_managed") for r in live))

    def test_one_line_helpers_build_the_full_route(self):
        spec = route_table.live("New Route", (RELAY, 9000), (VIP, 9001))
        route = spec.as_dict()
        self.assertEqual(
            (route["path"], route["strict_source_topic"], route["loop_guard_peers"]),
            ("intake", True, [RELAY, VIP]),
        )
        whole = route_table.live("Whole Chat", (-1001, None), (VIP, 9002)).as_dict()
        self.assertNotIn("strict_source_topic", whole)
        hist = route_table.history("Hist", (VIP, 9001), (route_table.MARKET_MAKERS, 99), last=30).as_dict()
        self.assertEqual((hist["path"], hist["owner_managed"], hist["backfill"]), ("owner", True, 30))
        self.assertNotIn("keep_links", whole)
        kept = route_table.live("Kept", (-1001, None), (VIP, 9002), keep_links=True).as_dict()
        self.assertIs(kept["keep_links"], True)
        alt = route_table.relay("Feed", (-1002, 7), 9003).as_dict()
        self.assertEqual((alt["dest_chat"], alt["dest_topic"], alt["path"]), (RELAY, 9003, "relay"))

    def test_owner_targets_follow_the_history_lines(self):
        from telegram_worker import owner_routes

        self.assertEqual(
            owner_routes.TARGETS,
            (
                (RELAY, 7250, VIP, 12161, 50),
                (VIP, 1364, route_table.MARKET_MAKERS, 28, 20),
                (VIP, 10877, route_table.MARKET_MAKERS, 8, 20),
                (VIP, 12161, route_table.MARKET_MAKERS, 24, 20),
                (VIP, 1364, route_table.GROUP_5980, 4, 50),
                (VIP, 12161, route_table.GROUP_5980, 6, 50),
            ),
        )

    def test_routes_py_applies_the_railway_switches(self):
        import importlib

        from telegram_worker import routes

        try:
            with patch.dict(os.environ, {"PAUSED_DEST_CHATS": f"{VIP}, x", "PAUSED_SOURCE_CHATS": ""}):
                self.assertEqual(
                    [r["name"] for r in importlib.reload(routes).ROUTES],
                    [
                        "Gotham FX To 5980 Topic8",
                        *VIP_RELAYS,
                        "Relay10171 To 5980 Topic2",
                        "Owner VIP1364 To Partner28",
                        "Owner VIP10877 To Partner8",
                        "Owner VIP12161 To Partner24",
                        "Owner VIP1364 To 5980 Topic4",
                        "Owner VIP12161 To 5980 Topic6",
                    ],
                )
            with patch.dict(os.environ, {"DISABLE_PROVIDER_ROUTES": "1"}):
                self.assertEqual(importlib.reload(routes).ROUTES, [])
        finally:
            importlib.reload(routes)

    def test_alt_routes_all_write_to_the_relay_group(self):
        alt = route_table.routes("ALT")
        self.assertEqual(len(alt), 9)
        self.assertEqual({r["dest_chat"] for r in alt}, {RELAY})
        self.assertEqual(sorted(r["dest_topic"] for r in alt), [2, 7250, *range(10393, 10400)])
        self.assertEqual(
            set(alt[0]), {"name", "source_chat", "source_topic", "dest_chat", "dest_topic", "path"}
        )

    def test_each_vip_group_has_its_own_relay_topic_that_feeds_nothing(self):
        specs = [route_table.one(name) for name in VIP_RELAYS]
        specs += [s for s in route_table.TABLE if s.worker == "ALT" and s.option("after_id")]
        topics = [s.dest_topic for s in specs]
        self.assertEqual(sorted(topics), [*range(10385, 10400), 10479], "one topic each, none shared")
        self.assertEqual({s.dest_chat for s in specs}, {RELAY})
        self.assertEqual(len({(s.source_chat, s.source_topic) for s in specs}), 16)
        read = {s.source_topic for s in route_table.TABLE if s.source_chat == RELAY}
        self.assertEqual(read & set(topics), set(), "read by the owner's accounts, copied nowhere else")
        inner = route_table.one("Inner Circle To Relay10388").as_dict()
        self.assertIs(inner["group_posts_only"], True, "its members can write in the group")

    def test_elite_circle_copies_only_what_the_group_itself_posts(self):
        from telegram_worker.engine.model import Route
        from telegram_worker.engine.rules import Rules

        legacy = route_table.one("Elite Circle To Relay7250").as_dict()
        self.assertEqual((legacy["source_chat"], legacy["dest_topic"]), (-1002691287413, 7250))
        route, rules = Route.from_legacy(legacy), Rules()
        other = Route.from_legacy(route_table.one("ALT RELAY 1").as_dict())

        def message(**extra):
            values = dict(
                id=1, message="GOLD SELL NOW", entities=None, media=None, fwd_from=None, from_id=None
            )
            return types.SimpleNamespace(**{**values, "sender_id": None, **extra})

        for mine in (message(), message(sender_id=-1002691287413)):
            self.assertIsNone(rules.skip_reason([mine], route))
        member = types.SimpleNamespace(user_id=8117301621)
        for theirs in (message(sender_id=8117301621), message(from_id=member)):
            self.assertEqual(rules.skip_reason([theirs], route), "member_message")
            self.assertIsNone(rules.skip_reason([theirs], other), "other sources are unchanged")

    def test_side_routes_and_lookup(self):
        self.assertEqual(route_table.one("SamGtrades To Exposed VIP").source_chat, -1004281603170)
        self.assertEqual(len(route_table.routes("MAIN")), 20)
        starts = [
            r["name"] for r in route_table.routes("MAIN") + route_table.routes("ALT") if r.get("from_start")
        ]
        self.assertEqual(starts, ["Relay10171 To 5980 Topic2"])
        with self.assertRaises(KeyError):
            route_table.one("No Such Route")

    def test_only_gotham_feeds_5980_topic_8_and_solidus_goes_nowhere(self):
        into = [r for r in route_table.TABLE if (r.dest_chat, r.dest_topic) == (route_table.GROUP_5980, 8)]
        self.assertEqual(
            [(r.name, r.source_chat, r.source_topic, r.path) for r in into],
            [("Gotham FX To 5980 Topic8", -1003087047858, None, "intake")],
        )
        self.assertNotIn(-1005611057340, [r.source_chat for r in route_table.TABLE])
        self.assertEqual([r.name for r in route_table.TABLE if r.option("keep_links")], [])

    def test_market_slayers_reaches_5980_topic_2_through_malta_only(self):
        (malta,) = route_table.routes("MALTA")
        self.assertEqual((malta["source_chat"], malta["source_topic"]), (route_table.MARKET_SLAYERS, None))
        self.assertEqual((malta["dest_chat"], malta["dest_topic"]), (RELAY, 10171))
        self.assertEqual((malta["path"], malta["after_id"]), ("intake", 26059))
        into = [r for r in route_table.TABLE if (r.dest_chat, r.dest_topic) == (route_table.GROUP_5980, 2)]
        self.assertEqual([(r.worker, r.source_chat, r.source_topic) for r in into], [("MAIN", RELAY, 10171)])

    def test_only_the_elite_chain_feeds_5980_topic_6(self):
        into = [r for r in route_table.TABLE if (r.dest_chat, r.dest_topic) == (route_table.GROUP_5980, 6)]
        self.assertEqual([(r.name, r.source_topic) for r in into], [("Owner VIP12161 To 5980 Topic6", 12161)])

    def test_validate_refuses_mistakes(self):
        ok = RouteSpec("ok", "MAIN", "intake", RELAY, 2, VIP, 1364)
        for bad, reason in (
            (RouteSpec("x", "MAIN", "relay", RELAY, 2, VIP, 1), "unknown worker/path"),
            (RouteSpec("ok", "MAIN", "intake", RELAY, 3, VIP, 1), "duplicate name"),
            (RouteSpec("y", "MAIN", "intake", RELAY, 2, VIP, 1364), "duplicate source/destination"),
            (RouteSpec("z", "MAIN", "intake", RELAY, 2, VIP, 5), "retired destination"),
            (route_table.live("z", (RELAY, 3), (VIP, 1364), after_id=9), "after_id needs an extra account"),
            (RouteSpec("z", "MAIN", "intake", RELAY, 2530, VIP, 9), "retired source"),
            (RouteSpec("z", "MAIN", "intake", RELAY, 7250, VIP, 11), "relay 7250 may only feed VIP12161"),
            (RouteSpec("z", "ALT", "relay", -1001, None, VIP, 9), "ALT writes only into the relay group"),
            (RouteSpec("z", "MAIN", "intake", VIP, 9, VIP, 9), "source and destination are the same"),
            (RouteSpec("z", "MAIN", "intake", RELAY, 9, VIP, None), "destination topic required"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                route_table.validate((ok, bad))


class AltSelectionTests(unittest.TestCase):
    """ALT takes its routes from the table only; a leftover ALT_ROUTES_JSON is ignored."""

    def select(self, env_value):
        import ast
        import logging

        from telegram_worker import owner_forwarding_policy as policy

        tree = ast.parse((ROOT / "telegram_worker/alt_worker_legacy.py").read_text(encoding="utf-8"))
        wanted = {"live_routes", "select_routes", "alt_vip5_block"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
        ns = {
            "os": os,
            "route_table": route_table,
            "owner_policy": policy,
            "log": logging.getLogger("alt-route-test"),
            "ALT_RETIRED_DEST_CHAT": VIP,
            "ALT_RETIRED_DEST_TOPIC": 5,
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<alt>", "exec"), ns)
        with patch.dict(os.environ, {"ALT_ROUTES_JSON": env_value}):
            return ns["select_routes"]()

    def test_routes_come_from_the_table(self):
        self.assertEqual(self.select(""), route_table.routes("ALT"))

    def test_a_leftover_railway_variable_is_ignored(self):
        with self.assertLogs("alt-route-test", "WARNING") as logs:
            routes = self.select(
                json.dumps([{"name": "old", "source_chat": 1, "dest_chat": 2, "dest_topic": 3}])
            )
        self.assertEqual(routes, route_table.routes("ALT"))
        self.assertIn("ALT_ROUTES_JSON is ignored", logs.output[0])


if __name__ == "__main__":
    unittest.main()
