"""One extra Telegram account on the delivery engine: python -m telegram_worker.account_worker

The first one is MALTA (16 Dec 2026, Railway service imperium-telegram-worker-malta). The account
is set by the service's variables, so another account is another service with the same code:

    ACCOUNT_NAME            MALTA: the worker name its routes use in route_table.py
    ACCOUNT_SESSION_STRING  the login, written by the login page on the owner's PC; never in the repo
    ACCOUNT_USER_ID         the Telegram id that login must belong to; any other account is refused
    DATA_DIR                the volume: message map, checkpoints, stops

Without a login it waits, and without routes it only keeps the account online and reads nothing.
New posts, filters, replies, retries, edits and deletions work as on MAIN (engine/).
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

from telegram_worker import liveness, route_table
from telegram_worker import owner_forwarding_policy as policy
from telegram_worker.engine.audit import run_replay_audit
from telegram_worker.engine.intake import (
    Checkpoints,
    Intake,
    first_start_checkpoint,
    group_by_source,
    last_delivered,
)
from telegram_worker.engine.mirror import Mirror, mapped_ids
from telegram_worker.engine.model import Send
from telegram_worker.engine.rules import entities_of, text_of
from telegram_worker.engine.runtime import DeliveryEngine, engine_route
from telegram_worker.state_store import open_message_map, register_shutdown_hook

log = logging.getLogger("imperium-account-worker")
Route = Dict[str, Any]
STALE_SECONDS = 600.0  # as on MAIN: a signal older than 10 minutes is reported, not sent


@dataclass(frozen=True)
class Settings:
    name: str
    api_id: int
    api_hash: str
    session: str
    user_id: int
    data_dir: Path
    connect_delay: int

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        env = os.environ if env is None else env
        return cls(
            name=env["ACCOUNT_NAME"].strip().upper(),
            api_id=int(env["API_ID"]),
            api_hash=env["API_HASH"],
            session=env.get("ACCOUNT_SESSION_STRING", "").strip(),
            user_id=int(env.get("ACCOUNT_USER_ID", "0") or 0),
            data_dir=Path(env.get("DATA_DIR", "/data")),
            connect_delay=max(0, int(env.get("TELEGRAM_CONNECT_DELAY_SECONDS", "5"))),
        )

    def __repr__(self) -> str:  # the login must never reach a log
        return (
            f"Settings(name={self.name!r}, logged_in={bool(self.session)}, data_dir={str(self.data_dir)!r})"
        )


class AccountWorker:
    """What the engine needs from a worker, for one account."""

    EMOJI_REGISTRY = None

    def __init__(self, name: str, client: Any, data_dir: Path, routes: Sequence[Route]) -> None:
        self.name = name
        self.client = client
        self.DATA_DIR = Path(data_dir)
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        policy.configure(self.DATA_DIR)
        policy.install_send_guard(client, log)
        self.ROUTES: List[Route] = [r for r in routes if not policy.is_stopped(r)]
        self.map_file = self.DATA_DIR / "message_map.json"
        self.message_map = open_message_map(self.DATA_DIR, self.map_file)
        self.engine = DeliveryEngine(self)
        self.mirror = Mirror(
            name, client, self.message_map, self._render, self._edit_blocked, save=self.save_map
        )
        self.intake: Optional[Intake] = None
        self.background: List[Any] = []

    # -- message map (the same keys as MAIN and ALT) ---------------------------
    @staticmethod
    def map_key(source_chat: int, source_id: int, dest_chat: int, dest_topic: Optional[int]) -> str:
        return f"{source_chat}:{source_id}:{dest_chat}:{dest_topic}"

    mapped_ids_from_value = staticmethod(mapped_ids)

    def remember_message(self, source: Any, copy: Any, route: Route, save: bool = True) -> None:
        copies = copy if isinstance(copy, list) else [copy]
        ids = [int(c.id) for c in copies if getattr(c, "id", None)]
        if source is None or not ids:
            return
        key = self.map_key(route["source_chat"], source.id, route["dest_chat"], route["dest_topic"])
        self.message_map[key] = ids[0] if len(ids) == 1 else ids
        if save:
            self.save_map()

    def save_map(self) -> None:
        self.message_map.snapshot_to(self.map_file)  # SQLite already has it; this is the rollback copy

    # -- routing -----------------------------------------------------------------
    def topic_of(self, message: Any, chat_id: int) -> Optional[int]:
        """The forum topic of a post. A plain reply's parent counts only if it is a topic we read."""
        reply = getattr(message, "reply_to", None)
        top = getattr(reply, "reply_to_top_id", None)
        if top:
            return int(top)
        parent = getattr(reply, "reply_to_msg_id", None)
        topics = {r["source_topic"] for r in self.ROUTES if int(r["source_chat"]) == int(chat_id)}
        return int(parent) if parent and parent in topics else None

    def routes_for(self, chat_id: int, message: Any) -> List[Route]:
        topic = self.topic_of(message, chat_id)
        return [
            r
            for r in self.ROUTES
            if int(r["source_chat"]) == int(chat_id) and r["source_topic"] in (None, topic)
        ]

    # -- delivery ----------------------------------------------------------------
    async def deliver(self, route: Route, unit: List[Any], reason: str) -> bool:
        return await self.engine.deliver(route, unit, live=True)

    def pending(self, route: Route, unit: List[Any]) -> bool:
        plan = self.engine.planner.plan(engine_route(route), unit, route, check_ledger=True)
        return isinstance(plan, Send)

    async def _first_checkpoint(self, source: Tuple[int, Optional[int]], routes: List[Route]) -> int:
        known = [last_delivered(self.message_map, r) for r in routes]
        return await first_start_checkpoint(self.client, source, known)

    async def _render(self, route: Route, message: Any) -> Tuple[str, Any]:
        return text_of(message), entities_of(message)

    def _edit_blocked(self, chat_id: int, message: Any) -> bool:
        """An edit that no route would send as a new post is not passed on."""
        rules = self.engine.planner.rules
        routes = self.routes_for(chat_id, message)
        return not any(rules.skip_reason([message], engine_route(r), r) is None for r in routes)

    async def on_edit(self, event: Any) -> None:
        try:
            await self.mirror.on_edit(
                event.chat_id, event.message, self.routes_for(event.chat_id, event.message)
            )
        except Exception as exc:
            log.exception("[ACCOUNT EDIT ERROR] %s %s: %s", self.name, type(exc).__name__, exc)

    async def on_delete(self, event: Any) -> None:
        try:
            await self.mirror.on_delete(event.chat_id, list(event.deleted_ids or []))
        except Exception as exc:
            log.exception("[ACCOUNT DELETE ERROR] %s %s: %s", self.name, type(exc).__name__, exc)

    # -- start -------------------------------------------------------------------
    async def connect(self, expected_user_id: int) -> Any:
        """Connects and loads the chat list. Refuses a dead login or any other account."""
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError(f"{self.name} is logged out of Telegram: log in again from the login page")
        me = await self.client.get_me()
        if int(me.id) != int(expected_user_id):
            raise RuntimeError(f"WRONG TELEGRAM ACCOUNT: expected={expected_user_id} actual={me.id}")
        while True:
            try:
                dialogs = await self.client.get_dialogs(limit=None)  # so every chat id can be used
                break
            except FloodWaitError as exc:
                log.warning("[ACCOUNT STARTUP FLOODWAIT] %s wait=%ss", self.name, exc.seconds)
                await asyncio.sleep(int(exc.seconds) + 1)
        log.warning(
            "[ACCOUNT READY] %s user_id=%s chats=%s routes=%s",
            self.name,
            me.id,
            len(dialogs),
            [r["name"] for r in self.ROUTES],
        )
        return me

    def start_routes(self) -> None:
        """Live copying, edits and deletions. With no routes nothing is read or sent."""
        if not self.ROUTES:
            return
        chats = sorted({int(r["source_chat"]) for r in self.ROUTES})
        self.client.add_event_handler(self.on_edit, events.MessageEdited(chats=chats))
        self.client.add_event_handler(self.on_delete, events.MessageDeleted(chats=chats))
        self.intake = Intake(
            self.name,
            self.client,
            group_by_source(self.ROUTES),
            self.deliver,
            Checkpoints(self.message_map.db),
            self.topic_of,
            self._first_checkpoint,
            pending=self.pending,
            stale_after=STALE_SECONDS,
        )
        register_shutdown_hook(self.intake.drain)
        self.intake.start()
        self.background.append(asyncio.create_task(run_replay_audit(self, self.engine.planner)))


async def main() -> None:
    from telegram_worker.health_monitor import install_health_monitor
    from telegram_worker.log_setup import configure_logging

    settings = Settings.from_env()
    configure_logging(f"imperium-telegram-worker-{settings.name.lower()}")
    if not settings.session or not settings.user_id:
        log.warning("[ACCOUNT NOT LOGGED IN] %s waits for its login; nothing is running", settings.name)
        await asyncio.Event().wait()  # the login page sets the variables, which restarts this service
    service = f"ExposedFX {settings.name}"
    await asyncio.sleep(settings.connect_delay)  # never two connections on one login during a redeploy
    client = TelegramClient(
        StringSession(settings.session),
        settings.api_id,
        settings.api_hash,
        device_model=f"Railway {settings.name}",  # how it shows in the phone's Settings > Devices
    )
    worker = AccountWorker(
        settings.name, client, settings.data_dir, route_table.routes(settings.name, "intake")
    )
    # The loop holds its tasks weakly, so the worker keeps what runs in the background.
    worker.background.append(liveness.LoopWatchdog(service, settings.data_dir, log).start())
    worker.background.append(liveness.start_heartbeat(service, client, log))
    await worker.connect(settings.user_id)
    if worker.ROUTES:
        worker.background.append(install_health_monitor(service, client, settings.data_dir))
    worker.start_routes()
    await client.run_until_disconnected()
    liveness.exit_disconnected(service, settings.data_dir, log)


if __name__ == "__main__":
    asyncio.run(main())
