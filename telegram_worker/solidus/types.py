"""Shared data shapes for the Solidus package (the contract between its modules)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class Signal:
    """One LIMIT signal parsed from an engine alert."""

    ref: str  # e.g. "1791757620000S": signal bar open time in ms + B or S
    side: str  # "BUY" or "SELL"
    symbol: str  # "XAUUSD"
    timeframe: str  # "3"
    entry: float
    sl: float
    tp1: float
    tp2: float
    tp3: float
    sl_pips: float
    tp_pips: tuple[float, float, float]
    tp_rr: tuple[float, float, float]


@dataclass(frozen=True)
class Update:
    """One lifecycle message for an earlier signal."""

    ref: str
    kind: str  # "fill" | "tp1" | "tp2" | "tp3" | "sl" | "cancel"
    price: Optional[float] = None
    pips: Optional[float] = None  # signed: + for a target, - for the stop


@dataclass(frozen=True)
class Formatted:
    """A channel-ready text: plain text plus Telethon formatting entities."""

    kind: str  # "signal" | "update"
    text: str
    entities: list[Any] = field(default_factory=list)
    signal: Optional[Signal] = None
    update: Optional[Update] = None


@dataclass(frozen=True)
class Post:
    """Something to send to the channel: optional PNG plus caption or text."""

    text: str
    entities: list[Any] = field(default_factory=list)
    image_png: Optional[bytes] = None
    name: str = "post"  # short label for logs and file names
