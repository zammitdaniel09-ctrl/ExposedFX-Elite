"""The Solidus animated emoji set and the brand line, one place for every message the channel gets.

Every id is an animated Telegram Premium custom emoji from packs installed on KratosFX (checked 15 Dec 2026:
all of them move). The text is the emoji's own unicode fallback, which Telegram shows in notifications and
wherever a custom emoji cannot be drawn. The sending account needs Premium; viewers do not.
SOLIDUS_EMOJI_<SLOT>=<document id> swaps one without a code change. Nothing here raises.
"""

from __future__ import annotations

import os
from typing import Any

HANDLE = "t.me/SolidusEngine"

SLOTS: dict[str, tuple[str, int]] = {
    "SIGNAL": ("\U0001f6a8", 5215504548470204229),  # flashing red siren: a new signal
    "ENTRY": ("➡️", 5213364323316935382),  # red chevron with a shine
    "TICK": ("✅", 6217569656132079210),  # red verified badge: target lines
    "HIT": ("✅", 5215326869968136718),  # red circled tick that draws itself: TP1 and TP2 reached
    "STOP": ("❌", 5210952531676504517),  # red cross
    "FILL": ("\U0001f534", 5215313353706057331),  # pulsing red dot: the trade is live
    "TROPHY": ("\U0001f3c6", 6194737030165959506),  # trophy: final target
    "CANCEL": ("⛔️", 5213415377593185638),  # black and red neon STOP
    "CLOSED": ("⛔️", 5215371279929976844),  # red neon CLOSED sign
    "NOTE": ("⚠️", 5420323339723881652),  # red warning triangle: the disclaimer
    "BRAND": ("⭐", 5364240928083046098),  # turning red verified badge: the brand line
    "NEWS": ("\U0001f4e3", 5215668805199473901),  # black, white and red megaphone
    "HIGH": ("\U0001f534", 5215313353706057331),  # high impact event
    "MEDIUM": ("⚫️", 6050825569568826016),  # dark ball: medium impact event
    "RESULTS": ("\U0001f4c8", 5244837092042750681),  # red chart line: results
    "SESSION": ("⏰", 5215394081911351762),  # ringing red clock: session open
    "WEEK": ("\U0001f5d3", 5413879192267805083),  # red calendar: week recap
}

# The last line of every message, in the {SLOT} and **bold** markup of formatter and desk.
BRAND_LINE = "{BRAND} **" + HANDLE + "**"


def utf16_len(value: str) -> int:
    return len((value or "").encode("utf-16-le")) // 2


def render(slot: str, offset: int = 0) -> tuple[str, list[Any]]:
    """(fallback text, [custom emoji entity at offset]); ("", []) for an unknown slot. Never raises."""
    text, document_id = SLOTS.get(slot, ("", 0))
    if not text:
        return "", []
    override = os.environ.get(f"SOLIDUS_EMOJI_{slot}", "").strip()
    if override.isdigit() and int(override) > 0:
        document_id = int(override)
    try:
        from telethon.tl.types import MessageEntityCustomEmoji

        return text, [
            MessageEntityCustomEmoji(offset=offset, length=utf16_len(text), document_id=document_id)
        ]
    except Exception:
        return text, []
