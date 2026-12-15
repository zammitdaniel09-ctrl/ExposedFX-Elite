"""The only scheduler of the Solidus package: daily posts on a 30 second tick.

Rules (docs/SOLIDUS_SPEC.md, task G7):
- each job runs at most once per local date in its own timezone; the date is written to
  DATA_DIR/solidus_schedule_v1.json (atomically) before the post is sent, so a crash or restart
  never posts it twice;
- a job first noticed more than 30 minutes after its time is marked skipped for that date, not posted late;
- a builder that returns None, raises or times out is logged and marked done for the date (no retry storm);
- the first start on a fresh state file never posts jobs whose time has already passed today;
- posts go out through sender.send_post only; nothing raises into the worker;
- builders read the ledger in a thread (asyncio.to_thread), never on the event loop (S3);
- a crash of the start or of a tick sends the owner one Saved Messages alert (solidus.alerts, 12 h window).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import os
import time as _time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from telegram_worker.solidus.types import Post

TAG = "[SOLIDUS SCHEDULE]"
STATE_FILE = "solidus_schedule_v1.json"
TICK_SECONDS = 30.0
LATE_LIMIT = dt.timedelta(minutes=30)
BUILD_TIMEOUT_SECONDS = 120.0
SEND_TIMEOUT_SECONDS = 180.0
WEEKDAYS = frozenset({0, 1, 2, 3, 4})  # Monday to Friday
FRIDAY = frozenset({4})

Builder = Callable[[dt.datetime, Any], Any]  # (now_utc, ledger) -> Post | None, sync or async
Sender = Callable[..., Awaitable[Optional[int]]]


@dataclass(frozen=True)
class Job:
    name: str
    at: dt.time  # local wall time in `tz`
    tz: str
    weekdays: frozenset[int]  # datetime.weekday() values in local time
    builder: Builder


async def _news(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    from telegram_worker.solidus import news

    return await news.build_news(now_utc)


async def _london_open(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    from telegram_worker.solidus import desk

    return await asyncio.to_thread(desk.build_session_open, now_utc, ledger, "london")


async def _new_york_open(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    from telegram_worker.solidus import desk

    return await asyncio.to_thread(desk.build_session_open, now_utc, ledger, "new_york")


class _DayRows:
    """The ledger with one day's rows read ahead in a thread, so eod.build_eod (which reads ledger.day on
    the loop) never touches SQLite there. Any other day goes to the real ledger."""

    def __init__(self, ledger: Any, day: dt.date, rows: list[Any]) -> None:
        self.ledger = ledger
        self.date = day
        self.rows = rows

    def day(self, date_utc: dt.date) -> list[Any]:
        return list(self.rows) if date_utc == self.date else list(self.ledger.day(date_utc))


async def _eod(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    from telegram_worker.solidus import eod

    day, _ = eod.report_day(now_utc)
    rows = list(await asyncio.to_thread(ledger.day, day))
    return await eod.build_eod(now_utc, _DayRows(ledger, day, rows))


async def _week_recap(now_utc: dt.datetime, ledger: Any) -> Optional[Post]:
    from telegram_worker.solidus import desk

    return await asyncio.to_thread(desk.build_week_recap, now_utc, ledger)


JOBS: tuple[Job, ...] = (
    Job("news", dt.time(7, 0), "Europe/London", WEEKDAYS, _news),
    Job("london_open", dt.time(8, 0), "Europe/London", WEEKDAYS, _london_open),
    Job("new_york_open", dt.time(9, 30), "America/New_York", WEEKDAYS, _new_york_open),
    Job("eod", dt.time(22, 5), "UTC", WEEKDAYS, _eod),
    Job("week_recap", dt.time(22, 15), "UTC", FRIDAY, _week_recap),
)


def _emit(log: Any, level: str, message: str) -> None:
    try:
        method = getattr(log, level, None)
        if callable(method):
            method(message)
        elif callable(log):
            log(message)
        else:
            print(message)
    except Exception:
        pass


def default_state_path() -> Path:
    return Path(os.environ.get("DATA_DIR") or "./data") / STATE_FILE


def _utc(now: dt.datetime) -> dt.datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def due_today(job: Job, now_utc: dt.datetime) -> Optional[tuple[str, dt.datetime]]:
    """(local date iso, scheduled time in UTC) for the job's local today, or None on a day it does not run."""
    tz = ZoneInfo(job.tz)
    local_now = _utc(now_utc).astimezone(tz)
    if local_now.weekday() not in job.weekdays:
        return None
    local_date = local_now.date()
    scheduled = dt.datetime.combine(local_date, job.at, tzinfo=tz).astimezone(dt.timezone.utc)
    return local_date.isoformat(), scheduled


async def _default_send(client: Any, post: Post) -> Optional[int]:
    from telegram_worker.solidus import sender

    # A daily post has no catch-up: a flood wait up to the sender's cap is slept (outside the send guard).
    return await sender.send_post(client, post, max_flood_sleep=sender.FLOODWAIT_MAX_SECONDS)


def _alert(client: Any, log: Any, key: str, text: str) -> None:
    try:
        from telegram_worker.solidus import alerts

        alerts.notify_soon(client, log, key, text)
    except Exception as exc:
        _emit(log, "warning", f"[SOLIDUS ALERT FAILED] key={key} {type(exc).__name__}: {exc}")


class Scheduler:
    """Job state plus one tick. run_schedule calls tick() every 30 seconds; tests call it with a fake clock."""

    def __init__(
        self,
        client: Any,
        log: Any,
        ledger: Any,
        *,
        state_path: Optional[Path] = None,
        jobs: Optional[tuple[Job, ...]] = None,
        send: Optional[Sender] = None,
    ) -> None:
        self.client = client
        self.log = log
        self.ledger = ledger
        self.state_path = Path(state_path) if state_path is not None else default_state_path()
        self.jobs = tuple(jobs) if jobs is not None else JOBS
        self.send = send or _default_send
        self.state, self.fresh = self._load()

    def _load(self) -> tuple[dict[str, dict[str, Any]], bool]:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            jobs = raw.get("jobs") if isinstance(raw, dict) else None
            if not isinstance(jobs, dict):
                raise ValueError("no jobs table")
            return {str(k): dict(v) for k, v in jobs.items() if isinstance(v, dict)}, False
        except FileNotFoundError:
            return {}, True
        except Exception as exc:
            _emit(self.log, "warning", f"{TAG} state file unreadable, starting fresh (no backfill): {exc!r}")
            return {}, True

    def _save(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            payload = json.dumps({"version": 1, "jobs": self.state}, indent=2, sort_keys=True)
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.state_path)
        except Exception as exc:
            _emit(self.log, "error", f"{TAG} could not save state: {exc!r}")

    def _mark(self, job: Job, date_iso: str, status: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"date": date_iso, "status": status, "at": round(_time.time(), 3)}
        entry.update(extra)
        self.state[job.name] = entry
        self._save()

    def done_on(self, name: str, date_iso: str) -> bool:
        return (self.state.get(name) or {}).get("date") == date_iso

    async def tick(self, now_utc: dt.datetime) -> list[tuple[str, str]]:
        """Check every job once. Returns (job, outcome) pairs for what happened on this tick."""
        now = _utc(now_utc)
        actions: list[tuple[str, str]] = []
        fresh, self.fresh = self.fresh, False
        for job in self.jobs:
            try:
                outcome = await self._check(job, now, fresh)
            except Exception as exc:  # never let one job stop the loop
                _emit(self.log, "error", f"{TAG} {job.name} check failed: {exc!r}")
                outcome = "error"
            if outcome:
                actions.append((job.name, outcome))
        if fresh and not self.state_path.exists():
            self._save()  # the next start is no longer a fresh start
        return actions

    async def _check(self, job: Job, now: dt.datetime, fresh: bool) -> Optional[str]:
        due = due_today(job, now)
        if due is None:
            return None
        date_iso, scheduled = due
        if now < scheduled or self.done_on(job.name, date_iso):
            return None
        if fresh:
            self._mark(job, date_iso, "seeded")
            _emit(
                self.log,
                "info",
                f"{TAG} {job.name} {date_iso}: time already passed on a fresh start, not posted",
            )
            return "seeded"
        if now - scheduled > LATE_LIMIT:
            self._mark(job, date_iso, "skipped_late", noticed=now.isoformat())
            _emit(self.log, "warning", f"{TAG} {job.name} {date_iso}: first noticed {now:%H:%M} UTC, skipped")
            return "skipped"
        self._mark(job, date_iso, "started")  # at most once: written before anything is sent
        return await self._run(job, now, date_iso)

    async def _run(self, job: Job, now: dt.datetime, date_iso: str) -> str:
        try:
            result = job.builder(now, self.ledger)
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, BUILD_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mark(job, date_iso, "build_error", error=repr(exc)[:300])
            _emit(self.log, "error", f"{TAG} {job.name} {date_iso}: builder failed, done for today: {exc!r}")
            return "build_error"
        if result is None:
            self._mark(job, date_iso, "nothing")
            _emit(self.log, "info", f"{TAG} {job.name} {date_iso}: builder returned nothing, done for today")
            return "nothing"
        try:
            msg_id = await asyncio.wait_for(self.send(self.client, result), SEND_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mark(job, date_iso, "send_error", error=repr(exc)[:300])
            _emit(self.log, "error", f"{TAG} {job.name} {date_iso}: send failed, done for today: {exc!r}")
            return "send_error"
        if msg_id is None:
            self._mark(job, date_iso, "send_failed")
            _emit(self.log, "error", f"{TAG} {job.name} {date_iso}: send returned no message id")
            return "send_failed"
        self._mark(job, date_iso, "done", msg_id=int(msg_id))
        _emit(self.log, "info", f"{TAG} {job.name} {date_iso}: posted message {msg_id}")
        return "posted"


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


async def run_schedule(
    client: Any,
    log: Any,
    ledger: Any,
    *,
    state_path: Optional[Path] = None,
    jobs: Optional[tuple[Job, ...]] = None,
    send: Optional[Sender] = None,
    now: Callable[[], dt.datetime] = _now_utc,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    max_ticks: Optional[int] = None,
) -> None:
    """Run the daily Solidus posts forever (max_ticks is for tests). Returns at once when the schedule is off."""
    try:
        from telegram_worker.solidus import config

        if not config.schedule_enabled():
            _emit(log, "info", f"{TAG} off (SOLIDUS_SCHEDULE is not 1)")
            return
        scheduler = Scheduler(client, log, ledger, state_path=state_path, jobs=jobs, send=send)
        names = ", ".join(f"{j.name} {j.at:%H:%M} {j.tz}" for j in scheduler.jobs)
        _emit(log, "info", f"{TAG} started: {names}")
    except Exception as exc:
        _emit(log, "error", f"{TAG} could not start: {exc!r}")
        _alert(client, log, "schedule_crash", f"Solidus scheduler could not start: {exc!r}"[:300])
        return
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        try:
            await scheduler.tick(now())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _emit(log, "error", f"{TAG} tick failed: {exc!r}")
            _alert(client, log, "schedule_crash", f"Solidus scheduler tick failed: {exc!r}"[:300])
        try:
            await sleep(TICK_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(TICK_SECONDS)
