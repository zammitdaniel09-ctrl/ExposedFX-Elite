"""Solidus settings, all from environment variables so a deploy changes nothing by itself."""

from __future__ import annotations

import os
from typing import Optional


def _int(name: str) -> Optional[int]:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def enabled() -> bool:
    """Master switch. Off unless SOLIDUS_ENABLED=1."""
    return os.environ.get("SOLIDUS_ENABLED", "").strip() == "1"


def schedule_enabled() -> bool:
    """Daily posts (news, end of day, desk notices). Off unless SOLIDUS_SCHEDULE=1."""
    return os.environ.get("SOLIDUS_SCHEDULE", "").strip() == "1"


def source_chat() -> Optional[int]:
    """Private intake chat where the TradingView webhook bot drops raw alerts."""
    return _int("SOLIDUS_SOURCE_CHAT")


def webhook_enabled() -> bool:
    """Take alerts straight from TradingView over HTTP instead of an intake chat. Off unless =1."""
    return os.environ.get("SOLIDUS_WEBHOOK", "").strip() == "1"


def live_enabled() -> bool:
    """Post fills, targets and stops when price touches them (live.py). Off unless SOLIDUS_LIVE=1."""
    return os.environ.get("SOLIDUS_LIVE", "").strip() == "1"


def webhook_port() -> int:
    return _int("PORT") or 8080


def dest_chat() -> int:
    """The Solidus channel."""
    return _int("SOLIDUS_DEST_CHAT") or -1005611057340


SYMBOL = "XAUUSD"
CHART_TIMEOUT_SECONDS = 20
STALE_SECONDS = 600  # an alert first seen later than this is recorded, not posted
CATCHUP_SECONDS = 30
