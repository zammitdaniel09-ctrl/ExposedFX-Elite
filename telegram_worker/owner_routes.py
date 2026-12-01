"""Exact owner routes: a one-time import of the last N posts, then durable live polling.

Imports run one at a time in table order, beside the routes already live, so a new
route's import never holds up live posts on the others.

Runs inside the already-authorized MAIN process; posts go through the delivery engine.
No new Telegram session, whole-chat fallback, deletion, or credential changes.
"""

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from telethon import events
from telethon.errors import FloodWaitError
from telegram_worker import owner_forwarding_policy as policy
from telegram_worker import route_table
from telegram_worker.state_store import SENDS

log = logging.getLogger("owner-routes-20261102")
# route_table.py history(...) lines: (source chat, topic, dest chat, topic, posts imported once)
TARGETS = tuple(
    (*spec.identity, int(spec.option("backfill", 0))) for spec in route_table.TABLE if spec.path == "owner"
)
STATE_FILE = "owner_requested_routes_20261102_v1.json"
# Only a backstop: a NewMessage in the source topic wakes the live loop at once.
LIVE_POLL_SECONDS = 15
# A post whose send keeps failing this long is skipped, so it cannot hold the route forever.
GIVE_UP_SECONDS = 3600


def load_state(path):
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("Invalid owner backfill state; refusing to overwrite it")
    return value


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def route_identity(route):
    return tuple(route[k] for k in ("source_chat", "source_topic", "dest_chat", "dest_topic"))


def topic_id(message):
    reply = getattr(message, "reply_to", None)
    return (
        getattr(reply, "reply_to_top_id", None)
        or getattr(message, "reply_to_top_id", None)
        or getattr(reply, "reply_to_msg_id", None)
        or getattr(message, "reply_to_msg_id", None)
    )


def mapped_ids(worker, route, unit):
    out = []
    for message in unit:
        values = worker.existing_destination_ids(message, route)
        if not isinstance(values, (list, tuple, set)):
            values = [values] if values else []
        for value in values:
            if value and int(value) not in out:
                out.append(int(value))
    return out


async def rpc(call):
    while True:
        try:
            return await call()
        except FloodWaitError as exc:
            await asyncio.sleep(max(1, int(exc.seconds)) + 1)


def note_failure(holder, ids, exc, route_name, logger):
    """Counts one failed send of a source post in holder["failures"].

    True once the post has failed for GIVE_UP_SECONDS: it is reported and the
    caller moves its checkpoint past it. Flood waits are slept through and
    permanent access errors stop the route, so neither counts.
    """
    if isinstance(exc, FloodWaitError) or policy.permanent_access_error(exc):
        return False
    now = time.time()
    record = holder.setdefault("failures", {}).setdefault(str(ids[0]), {"first": now, "attempts": 0})
    record["attempts"] += 1
    if now - record["first"] < GIVE_UP_SECONDS:
        return False
    del holder["failures"][str(ids[0])]
    logger.error("[INTAKE GAVE UP] route=%s ids=%s attempts=%s", route_name, list(ids), record["attempts"])
    return True


async def verify_roots(worker, route):
    for side in ("source", "dest"):
        root = await rpc(
            lambda: worker.client.get_messages(route[side + "_chat"], ids=route[side + "_topic"])
        )
        if (
            not root
            or not getattr(root, "action", None)
            or type(root.action).__name__ != "MessageActionTopicCreate"
        ):
            raise RuntimeError("Owner topic unavailable: " + side)


async def verify_copies(worker, route, ids):
    if not ids:
        return 0
    current = await rpc(lambda: worker.client.get_messages(route["dest_chat"], ids=ids))
    current = current if isinstance(current, (list, tuple)) else [current]
    found = {int(m.id) for m in current if m and topic_id(m) == route["dest_topic"]}
    if set(ids) != found:
        raise RuntimeError("Owner destination mapping verification incomplete")
    return len(found)


async def copy_unit(worker, route, unit):
    """("existing" | "sent" | "filtered", destination ids) for one post.

    Delivered by the MAIN delivery engine (telegram_worker/engine). Never
    imports a reply's older parent merely to satisfy this history request.
    """
    return await worker.DELIVERY_ENGINE.copy_unit(sys.modules[__name__], route, unit)


def _copyable(worker, message, route):
    if message is None or int(getattr(message, "id", 0) or 0) == route.get("source_topic"):
        return False
    return bool(worker.text_of(message) or worker.is_real_media(message))


def units(worker, route, messages, count=None):
    """Oldest-first logical posts; an album is one unit and is never split."""
    messages = sorted(
        (m for m in messages if _copyable(worker, m, route)), key=lambda m: int(getattr(m, "id", 0) or 0)
    )
    result, used = [], set()
    for message in messages:
        if int(message.id) in used:
            continue
        grouped_id = getattr(message, "grouped_id", None)
        unit = [m for m in messages if grouped_id and getattr(m, "grouped_id", None) == grouped_id] or [
            message
        ]
        used.update(int(m.id) for m in unit)
        result.append(unit)
    result = result[-50:]
    return result[-count:] if count else result


async def bootstrap_route(worker, route, count, entry, state, path):
    key = policy.identity(route)
    if entry.get("status") in {"done", "stopped"}:
        return
    await verify_roots(worker, route)
    if not entry.get("selected_units"):
        messages = list(
            await rpc(
                lambda: worker.client.get_messages(
                    route["source_chat"], reply_to=route["source_topic"], limit=1000
                )
            )
            or []
        )
        # Topic API is authoritative; positive metadata for a different topic
        # is rejected too. No whole-chat fallback.
        messages = [
            m
            for m in messages
            if int(m.id) != route["source_topic"] and (topic_id(m) in (None, route["source_topic"]))
        ]
        selected = units(worker, route, messages, count)
        if not selected:
            raise RuntimeError("Owner source returned no copyable posts")
        entry.update(
            status="running",
            selected_units=[[int(m.id) for m in u] for u in selected],
            requested=count,
            selected=len(selected),
            completed={},
            sent=0,
            existing=0,
            filtered=0,
            last_source_id=0,
            started_at=time.time(),
        )
        state[key] = entry
        save_state(path, state)
        log.warning(
            "[OWNER BACKFILL SELECTED] contract=%s requested=%s selected=%s FIRST_ROUTE_PRIORITY=True",
            key,
            count,
            len(selected),
        )
    for ids in entry["selected_units"]:
        token = ",".join(str(i) for i in ids)
        if token in entry["completed"]:
            continue
        raw = await rpc(lambda: worker.client.get_messages(route["source_chat"], ids=ids))
        raw = raw if isinstance(raw, (list, tuple)) else [raw]
        unit = [m for m in raw if m]
        if len(unit) != len(ids) or any(topic_id(m) not in (None, route["source_topic"]) for m in unit):
            raise RuntimeError("Owner source selection changed or crossed topics")
        async with SENDS.sending():
            outcome, destinations = await copy_unit(worker, route, unit)
            entry["completed"][token] = {"outcome": outcome, "dest_ids": destinations}
            entry[outcome] += 1
            entry["last_source_id"] = max(entry["last_source_id"], max(ids))
            save_state(path, state)
        log.warning(
            "[OWNER BACKFILL POST] contract=%s outcome=%s progress=%s/%s",
            key,
            outcome,
            len(entry["completed"]),
            entry["selected"],
        )
        await asyncio.sleep(0.4)
    dest_ids = sorted({i for value in entry["completed"].values() for i in value["dest_ids"]})
    entry["verified_destination_messages"] = await verify_copies(worker, route, dest_ids)
    entry.update(status="done", completed_at=time.time())
    save_state(path, state)
    log.warning(
        "[OWNER BACKFILL DONE] contract=%s selected=%s sent=%s existing=%s filtered=%s verified_messages=%s",
        key,
        entry["selected"],
        entry["sent"],
        entry["existing"],
        entry["filtered"],
        entry["verified_destination_messages"],
    )


def stop(worker, route, entry, state, path, reason):
    """Returns False while the policy is still confirming a transient-looking reason."""
    policy.stop_route(route, reason, log)
    if not policy.is_stopped(route):
        return False
    entry.update(status="stopped", stopped_reason=reason, stopped_at=time.time())
    state[policy.identity(route)] = entry
    save_state(path, state)
    return True


async def live_cycle(worker, route, entry, state, path):
    checkpoint = int(entry["last_source_id"])
    # Oldest unseen first, rather than truncating a recent-history catch-up.
    messages = [
        m
        async for m in worker.client.iter_messages(
            route["source_chat"], reply_to=route["source_topic"], min_id=checkpoint, reverse=True, limit=50
        )
    ]
    if messages and getattr(messages[-1], "grouped_id", None):
        # A page boundary may cut a ten-item album. Read the exact topic's
        # neighbouring IDs and include only members of that same album.
        last = messages[-1]
        neighbours = await rpc(
            lambda: worker.client.get_messages(
                route["source_chat"],
                reply_to=route["source_topic"],
                min_id=max(checkpoint, int(last.id) - 10),
                max_id=int(last.id) + 11,
                limit=30,
            )
        )
        combined = {int(m.id): m for m in messages}
        for candidate in neighbours or []:
            if getattr(candidate, "grouped_id", None) == last.grouped_id and int(candidate.id) > checkpoint:
                combined[int(candidate.id)] = candidate
        messages = sorted(combined.values(), key=lambda m: int(m.id))
    selected = units(worker, route, messages)
    for unit in selected:
        if any(topic_id(m) not in (None, route["source_topic"]) for m in unit):
            raise RuntimeError("Owner live topic mismatch")
        if getattr(unit[0], "grouped_id", None):
            dates = [m.date.timestamp() for m in unit if getattr(m, "date", None)]
            if dates and time.time() - max(dates) < 2:
                break
        ids = [int(m.id) for m in unit]
        async with SENDS.sending():
            try:
                outcome, destinations = await copy_unit(worker, route, unit)
            except Exception as exc:
                if not note_failure(entry, ids, exc, route.get("name"), log):
                    save_state(path, state)  # the first failure time survives a restart
                    raise
                entry["last_source_id"] = max(ids)
                save_state(path, state)
                continue
            entry.get("failures", {}).pop(str(ids[0]), None)
            entry["last_source_id"] = max(ids)
            entry["last_live_outcome"] = outcome
            entry["last_live_at"] = time.time()
            if destinations:
                entry["last_live_dest_ids"] = destinations
            save_state(path, state)
        log.warning(
            "[OWNER LIVE POST] contract=%s outcome=%s source_id=%s",
            policy.identity(route),
            outcome,
            entry["last_source_id"],
        )


async def import_then_join(worker, jobs, state, path, join):
    """One-time imports, one at a time in table order; each finished route joins the live loop.

    A transient failure retries that import (later imports wait for it); a permanent
    access or payment error stops only the failing route, as the owner instructed."""
    for route, count in jobs:
        key = policy.identity(route)
        entry = state[key]
        while True:
            try:
                await bootstrap_route(worker, route, count, entry, state, path)
                join(route)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = policy.permanent_access_error(exc)
                if reason and stop(worker, route, entry, state, path, reason):
                    break
                log.warning("[OWNER BACKFILL WAIT] contract=%s error=%s", key, type(exc).__name__)
                await asyncio.sleep(15)
    log.warning("[OWNER BACKFILLS COMPLETE] routes=%s", len(jobs))


async def run_owner_requested_routes(worker):
    path = Path(worker.DATA_DIR) / STATE_FILE
    state = load_state(path)
    # Let the existing runtime install its reply/media wrappers first.
    for _ in range(240):
        if getattr(worker, "GLOBAL_REPLY_HARDENING", None) is not None:
            break
        await asyncio.sleep(0.25)
    else:
        raise RuntimeError("Owner routes waiting for production copy hardening")
    routes, active, jobs = [], [], []
    for contract in TARGETS:
        matches = [r for r in worker.ROUTES if route_identity(r) == contract[:4]]
        if len(matches) != 1:
            log.error("[OWNER ROUTE MISSING] contract=%s matches=%s", contract[:4], len(matches))
            continue
        route = matches[0]
        entry = state.setdefault(policy.identity(route), {})
        if policy.is_stopped(route) or entry.get("status") == "stopped":
            continue
        routes.append(route)
        if entry.get("status") == "done":
            active.append(route)
        else:
            jobs.append((route, contract[4]))
    # Speed (owner request 3 Nov 2026): a NewMessage in a route's exact source
    # topic wakes that route at once; a full sweep every LIVE_POLL_SECONDS
    # remains the backstop for any missed update.
    wake = asyncio.Event()
    pending = set()
    by_source = {}

    def join(route):
        active.append(route)
        by_source.setdefault(int(route["source_chat"]), []).append(route)
        wake.set()

    for route in active:
        by_source.setdefault(int(route["source_chat"]), []).append(route)
    log.warning(
        "[OWNER REQUESTED LIVE READY] active_routes=%s importing=%s EVENT_WAKE=True", len(active), len(jobs)
    )

    async def on_new(event):
        topic = topic_id(event.message)
        for candidate in by_source.get(int(event.chat_id or 0), ()):
            if topic == candidate["source_topic"]:
                pending.add(policy.identity(candidate))
                wake.set()

    add_handler = getattr(worker.client, "add_event_handler", None)
    handler = None
    if routes and add_handler:
        handler = (on_new, events.NewMessage(chats=sorted({int(r["source_chat"]) for r in routes})))
        add_handler(*handler)
    importer = None
    if jobs:
        importer = asyncio.ensure_future(import_then_join(worker, jobs, state, path, join))
        importer.add_done_callback(lambda _: wake.set())
    try:
        last_full = 0.0
        while active or (importer is not None and not importer.done()):
            full = not pending or time.monotonic() - last_full >= LIVE_POLL_SECONDS
            due = [r for r in active if full or policy.identity(r) in pending]
            if full:
                last_full = time.monotonic()
            pending.clear()
            wake.clear()
            for route in due:
                if route not in active:
                    continue
                entry = state[policy.identity(route)]
                if policy.is_stopped(route):
                    active.remove(route)
                    continue
                try:
                    await live_cycle(worker, route, entry, state, path)
                    policy.note_success(route)
                except asyncio.CancelledError:
                    raise
                except FloodWaitError as exc:
                    await asyncio.sleep(max(1, int(exc.seconds)) + 1)
                except Exception as exc:
                    reason = policy.permanent_access_error(exc)
                    if reason and stop(worker, route, entry, state, path, reason):
                        active.remove(route)
                    else:
                        log.warning(
                            "[OWNER LIVE WAIT] contract=%s error=%s",
                            policy.identity(route),
                            type(exc).__name__,
                        )
            try:
                await asyncio.wait_for(wake.wait(), LIVE_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        # A restarted task must not stack a second handler on the shared client.
        if importer is not None:
            importer.cancel()
        if handler:
            worker.client.remove_event_handler(*handler)
