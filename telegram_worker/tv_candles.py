"""Recent candles from TradingView's public chart socket, no browser and no login (11 Dec 2026).

Used only by the SamGtrades relay (MAIN) to draw the signal chart. One websocket connection opens one chart
session per timeframe, all at once, and each session answers with a `timescale_update` holding its candles.

Protocol (unauthenticated, header Origin: https://www.tradingview.com):
  every frame is "~m~<len>~m~<json>"; heartbeats "~h~N" are echoed back framed the same way;
  set_auth_token ["unauthorized_user_token"], chart_create_session [cs, ""],
  resolve_symbol [cs, "sds_sym_1", "=" + json {"symbol", "adjustment"}],
  create_series [cs, "sds_1", "s1", "sds_sym_1", tf, n, ""];
  a timescale_update carries p[1]["sds_1"]["s"] = [{"v": [time, open, high, low, close, volume]}, ...];
  critical_error / symbol_error / series_error / protocol_error mean the request failed.

The candle still forming (bar time + timeframe > now) is dropped. Callers put their own overall timeout
around fetch_bars; this module never retries.
"""

from __future__ import annotations

import json
import random
import re
import string
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Sequence, Union, cast

URL = "wss://data.tradingview.com/socket.io/websocket?type=chart"
ORIGIN = "https://www.tradingview.com"
TIMEFRAMES = ("1", "5", "15", "60", "240")
BARS = 300
SYMBOLS = {"XAUUSD": "FOREXCOM:XAUUSD"}
ERRORS = ("critical_error", "symbol_error", "series_error", "protocol_error")
_FRAME_RE = re.compile(r"~m~\d+~m~")

Rows = List[List[float]]


class Socket(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> Union[str, bytes]: ...

    async def close(self) -> None: ...


Connect = Callable[[], Awaitable[Socket]]


class CandleError(RuntimeError):
    """TradingView refused the request or answered something unusable."""


def tv_symbol(symbol: str) -> str:
    """XAUUSD -> FOREXCOM:XAUUSD; any other plain symbol -> FOREXCOM:<SYM>; an exchange prefix is kept."""
    value = str(symbol).strip().upper().replace("/", "")
    if ":" in value:
        return value
    return SYMBOLS.get(value, f"FOREXCOM:{value}")


def frame(method: str, params: Sequence[Any]) -> str:
    body = json.dumps({"m": method, "p": list(params)}, separators=(",", ":"))
    return f"~m~{len(body)}~m~{body}"


def split_frames(raw: str) -> List[str]:
    return [part for part in _FRAME_RE.split(raw) if part]


def session_id(rng: random.Random) -> str:
    return "cs_" + "".join(rng.choice(string.ascii_lowercase) for _ in range(12))


def opening_frames(symbol: str, sessions: Dict[str, str], n: int) -> List[str]:
    """Everything sent up front: the token, then one chart session per timeframe."""
    resolved = "=" + json.dumps({"symbol": tv_symbol(symbol), "adjustment": "splits"})
    out = [frame("set_auth_token", ["unauthorized_user_token"])]
    for cs, tf in sessions.items():
        out += [
            frame("chart_create_session", [cs, ""]),
            frame("resolve_symbol", [cs, "sds_sym_1", resolved]),
            frame("create_series", [cs, "sds_1", "s1", "sds_sym_1", tf, int(n), ""]),
        ]
    return out


def finished(rows: Rows, tf: str, now: float) -> Rows:
    """Only closed candles: a bar whose period has not ended yet is dropped."""
    return [row for row in rows if row[0] + int(tf) * 60 <= now]


class Collector:
    """Reads socket text and keeps each session's candles; returns the heartbeat echoes to send back."""

    def __init__(self, sessions: Dict[str, str]) -> None:
        self.sessions = dict(sessions)
        self.out: Dict[str, Rows] = {}

    @property
    def done(self) -> bool:
        return len(self.out) == len(self.sessions)

    def feed(self, raw: str) -> List[str]:
        replies = []
        for part in split_frames(raw):
            if part.startswith("~h~"):
                replies.append(f"~m~{len(part)}~m~{part}")
            elif part.startswith("{"):
                self._message(json.loads(part))
        return replies

    def _message(self, data: Dict[str, Any]) -> None:
        method = data.get("m")
        params = data.get("p") or []
        if method in ERRORS:
            raise CandleError(f"tradingview {method}: {str(params)[:200]}")
        if method != "timescale_update" or len(params) < 2 or not isinstance(params[1], dict):
            return
        tf = self.sessions.get(str(params[0]))
        series = params[1].get("sds_1")
        if tf is None or not isinstance(series, dict) or "s" not in series:
            return
        self.out[tf] = [[float(value) for value in item["v"][:5]] for item in series["s"]]


async def _default_connect() -> Socket:
    from websockets.asyncio.client import connect
    from websockets.typing import Origin

    socket = await connect(URL, origin=Origin(ORIGIN), max_size=2**24, open_timeout=10)
    return cast(Socket, socket)


async def fetch_bars(
    symbol: str,
    timeframes: Sequence[str] = TIMEFRAMES,
    n: int = BARS,
    *,
    connect: Optional[Connect] = None,
    clock: Callable[[], float] = time.time,
    rng: Optional[random.Random] = None,
) -> Dict[str, Rows]:
    """{tf: [[time, open, high, low, close], ...]} oldest first, closed candles only, for every timeframe asked."""
    rng = rng or random.Random()
    sessions = {session_id(rng): str(tf) for tf in timeframes}
    collector = Collector(sessions)
    socket = await (connect or _default_connect)()
    try:
        for message in opening_frames(symbol, sessions, n):
            await socket.send(message)
        while not collector.done:
            raw = await socket.recv()
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            for reply in collector.feed(text):
                await socket.send(reply)
    finally:
        await socket.close()
    now = clock()
    return {tf: finished(rows, tf, now) for tf, rows in collector.out.items()}
