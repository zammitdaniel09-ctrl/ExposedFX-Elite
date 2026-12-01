"""Owner instruction 2026-11-02: stop inaccessible/paid forwarding, never retry it.

This file contains routing policy, not Telegram credentials. Existing message
maps/checkpoints are never changed here. New runtime stops have their own file.
"""

import json
import os
import re
import time
from pathlib import Path

STOPPED_SOURCE_CHATS = frozenset(
    {
        -1002817163788,
        -1002385852838,
        -1003903223523,
        -1003423126440,
        -1003753584094,
        -1003788774930,
        -1003803259179,
        -1003902184158,
        -1003371106919,
        -1003893360328,
        -1003904372271,
        -1003229476368,
        -1003801452999,  # Current ChannelPrivateError in MAIN.
        -1003252087470,
        -1004347858259,
        -1004369388188,  # ALT.
    }
)
# 2026-11-03: owner paused the Hub (-1003918958200), Partner
# (-1004442967052), Jamie SUB IB (-1003802436353) and Market Slayers
# forwarding (-1004365831817) destinations. Route definitions stay in
# routes.py and are archived in docs/paused_routes_20261103.md; removing an
# id here restores them.
STOPPED_DEST_CHATS = frozenset(
    {-1003216105903, -1003918958200, -1004442967052, -1003802436353, -1004365831817}
)
WRITE_REQUESTS = frozenset(
    {
        "SendMessageRequest",
        "SendMediaRequest",
        "SendMultiMediaRequest",
        "ForwardMessagesRequest",
        "EditMessageRequest",
        "SendInlineBotResultRequest",
    }
)
STOPPED_DEST_TOPICS = frozenset({(-1003885074241, 4660)})
# VIP topics 7, 9 and 11 no longer exist in Telegram: a post sent there lands in VIP General
# (found 1 Dec 2026). Their routes were removed; the send guard refuses new posts into them.
DELETED_DEST_TOPICS = frozenset({(-1003726286301, 7), (-1003726286301, 9), (-1003726286301, 11)})
REOPENED_7250_DESTINATION = (-1003726286301, 12161)
_RUNTIME = None
_PATH = None


def identity(route):
    return ":".join(str(route.get(k)) for k in ("source_chat", "source_topic", "dest_chat", "dest_topic"))


def relay7250_allowed(route):
    return (int(route.get("dest_chat") or 0), int(route.get("dest_topic") or 0)) == REOPENED_7250_DESTINATION


def known_stopped(route):
    return (
        int(route.get("source_chat") or 0) in STOPPED_SOURCE_CHATS
        or int(route.get("dest_chat") or 0) in STOPPED_DEST_CHATS
        or (int(route.get("dest_chat") or 0), int(route.get("dest_topic") or 0)) in STOPPED_DEST_TOPICS
    )


def configure(data_dir):
    global _RUNTIME, _PATH
    path = Path(data_dir) / "owner_stopped_forwarding_20261102.json"
    if _PATH == path and _RUNTIME is not None:
        return
    _PATH = path
    if path.exists():
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError("Invalid owner stop ledger; preserving it")
        _RUNTIME = value
    else:
        _RUNTIME = {}


def is_stopped(route):
    return known_stopped(route) or identity(route) in (_RUNTIME or {})


# A cold entity cache or a brief Telegram hiccup looks the same as lost
# access. These reasons must repeat over CONFIRM_SECONDS before the stop is
# written; real access losses (private, banned, paid, forbidden) stop at once.
CONFIRM_REASONS = frozenset({"EntityUnavailable", "TopicUnavailable"})
CONFIRM_STRIKES = 3
CONFIRM_SECONDS = 600
_STRIKES = {}
# False while MAIN's start-up chat list has not loaded (e.g. a flood wait):
# "entity unavailable" then means "not cached yet", never "access lost".
ENTITY_CACHE_READY = True


def note_success(route):
    """A route that worked again: its pending stop strikes no longer count."""
    _STRIKES.pop(identity(route), None)


def _confirmed(key, reason, logger, route):
    if str(reason) not in CONFIRM_REASONS:
        return True
    if str(reason) == "EntityUnavailable" and not ENTITY_CACHE_READY:
        if logger:
            logger.warning(
                "[OWNER ROUTE STOP PENDING] route=%s contract=%s reason=%s strike=0 "
                "entity_cache_loading=True RETRY=True",
                route.get("name"),
                key,
                reason,
            )
        return False
    strikes = _STRIKES.setdefault(key, [])
    strikes.append(time.time())
    if len(strikes) >= CONFIRM_STRIKES and strikes[-1] - strikes[0] >= CONFIRM_SECONDS:
        return True
    if logger:
        logger.warning(
            "[OWNER ROUTE STOP PENDING] route=%s contract=%s reason=%s strike=%s RETRY=True",
            route.get("name"),
            key,
            reason,
            len(strikes),
        )
    return False


def stop_route(route, reason, logger=None):
    if _RUNTIME is None:
        configure(os.environ.get("DATA_DIR") or "./data")
    key = identity(route)
    if key in _RUNTIME:
        return
    if not _confirmed(key, reason, logger, route):
        return
    _RUNTIME[key] = {"reason": str(reason)}
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(_RUNTIME, sort_keys=True), encoding="utf-8")
    tmp.replace(_PATH)
    if logger:
        logger.warning(
            "[OWNER ROUTE STOPPED] route=%s contract=%s reason=%s RETRY=False NOT_DELIVERED=True",
            route.get("name"),
            key,
            reason,
        )


# Forum groups whose General topic the owner stopped (19 Nov 2026: Market Makers;
# 1 Dec 2026: IMPERIUM FX VIP). A new post or forward with no topic is refused
# there; posts into its other topics, and edits, still go through.
STOPPED_GENERAL_CHATS = frozenset({-1003786932333, -1003726286301})
NEW_POST_REQUESTS = WRITE_REQUESTS - {"EditMessageRequest"}


def _topic(request):
    """Forum topic a new post or forward goes to (None = General)."""
    reply = getattr(request, "reply_to", None)
    return (
        getattr(request, "top_msg_id", None)
        or getattr(reply, "top_msg_id", None)
        or getattr(reply, "reply_to_msg_id", None)
    )


def _into_general(request):
    return not _topic(request)


def blocked_write(request):
    """True for a send/forward/edit whose destination the owner stopped."""
    name = type(request).__name__
    if name not in WRITE_REQUESTS:
        return False
    peer = getattr(request, "to_peer", None) or getattr(request, "peer", None)
    try:
        from telethon import utils

        chat = int(utils.get_peer_id(peer))
    except Exception:
        return False
    if chat in STOPPED_DEST_CHATS:
        return True
    if name not in NEW_POST_REQUESTS:
        return False
    if chat in STOPPED_GENERAL_CHATS and _into_general(request):
        return True
    return (chat, int(_topic(request) or 0)) in STOPPED_DEST_TOPICS | DELETED_DEST_TOPICS


def install_send_guard(client, logger=None):
    """Refuse writes to stopped chats on every code path of this client.

    Raises ChatWriteForbiddenError, which callers already treat as permanent,
    so routes stop instead of retrying. Reads and deletes are unaffected."""
    if getattr(client, "_owner_send_guard", False):
        return
    from telethon import utils
    from telethon.errors import ChatWriteForbiddenError

    original = client._call

    async def guarded_call(sender, request, ordered=False, flood_sleep_threshold=None):
        for item in (request if utils.is_list_like(request) else (request,)):
            if blocked_write(item):
                if logger:
                    logger.warning("[OWNER DEST STOPPED] request=%s NOT_SENT=True", type(item).__name__)
                raise ChatWriteForbiddenError(request=item)
        return await original(sender, request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)

    client._call = guarded_call
    client._owner_send_guard = True


def permanent_access_error(exc):
    names = {c.__name__ for c in type(exc).__mro__}
    permanent = {
        "ChannelPrivateError",
        "ChatWriteForbiddenError",
        "ChatSendPlainForbiddenError",
        "ChatSendMediaForbiddenError",
        "ChatSendPhotosForbiddenError",
        "ChatSendVideosForbiddenError",
        "ChatSendDocsForbiddenError",
        "ChatSendAudiosForbiddenError",
        "ChatSendVoicesForbiddenError",
        "ChatSendRoundvideosForbiddenError",
        "ChatSendStickersForbiddenError",
        "ChatSendGifsForbiddenError",
        "ChatSendPollForbiddenError",
        "ChatAdminRequiredError",
        "ChatRestrictedError",
        "UserBannedInChannelError",
        "TopicClosedError",
        "TopicDeletedError",
    }
    if names & permanent:
        return sorted(names & permanent)[0]
    text = str(getattr(exc, "message", "") or exc)
    if re.search(r"\bALLOW_PAYMENT_REQUIRED(?:_\d+)?\b", text):
        return "PaidMessagesRequired"
    if getattr(exc, "code", None) == 403:
        return "TelegramForbidden"
    if isinstance(exc, ValueError) and "Could not find" in text and "input entity" in text:
        return "EntityUnavailable"
    if isinstance(exc, RuntimeError) and text.startswith("Owner topic unavailable:"):
        return "TopicUnavailable"
    return None
