"""Solidus scheduler: fake clock, fake builders, fake sender; no network and no Telegram."""

import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
package = sys.modules.setdefault("telegram_worker", types.ModuleType("telegram_worker"))
package.__path__ = [str(ROOT / "telegram_worker")]
from telegram_worker import solidus as solidus_pkg  # noqa: E402
from telegram_worker.solidus import schedule  # noqa: E402
from telegram_worker.solidus.types import Post  # noqa: E402

UTC = dt.timezone.utc


def utc(*args):
    return dt.datetime(*args, tzinfo=UTC)


class Recorder:
    """Fake builders and a fake send_post that record what was posted and when."""

    def __init__(self):
        self.built = []
        self.sent = []
        self.next_id = 100

    def builder(self, name, *, result="post", raises=False):
        async def build(now_utc, ledger):
            self.built.append((name, now_utc))
            if raises:
                raise RuntimeError(f"{name} exploded")
            return None if result is None else Post(text=f"{name} text", name=name)

        return build

    async def send(self, client, post):
        self.next_id += 1
        self.sent.append((post.name, self.now))
        return self.next_id

    now = None


def real_table_with(recorder):
    """The real job table (times, zones, weekdays) with fake builders."""
    return tuple(
        schedule.Job(j.name, j.at, j.tz, j.weekdays, recorder.builder(j.name)) for j in schedule.JOBS
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / schedule.STATE_FILE
        self.rec = Recorder()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, jobs=None, send=None):
        return schedule.Scheduler(
            None,
            mock.Mock(),
            object(),
            state_path=self.path,
            jobs=jobs or real_table_with(self.rec),
            send=send or self.rec.send,
        )

    def seed_state(self, jobs=None):
        """A non-fresh state file (as after an earlier run), so late and normal rules apply."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"version": 1, "jobs": jobs or {}}), encoding="utf-8")

    def run_clock(self, scheduler, start, end, step=30):
        async def go():
            now = start
            while now <= end:
                self.rec.now = now
                await scheduler.tick(now)
                now += dt.timedelta(seconds=step)

        asyncio.run(go())

    def sent_times(self):
        return {name: [t for n, t in self.rec.sent if n == name] for name, _ in self.rec.sent}


class JobTableTests(unittest.TestCase):
    def test_job_table(self):
        table = {(j.name, j.at.strftime("%H:%M"), j.tz, tuple(sorted(j.weekdays))) for j in schedule.JOBS}
        weekdays = (0, 1, 2, 3, 4)
        self.assertEqual(
            table,
            {
                ("news", "07:00", "Europe/London", weekdays),
                ("london_open", "08:00", "Europe/London", weekdays),
                ("new_york_open", "09:30", "America/New_York", weekdays),
                ("eod", "22:05", "UTC", weekdays),
                ("week_recap", "22:15", "UTC", (4,)),
            },
        )
        self.assertEqual(schedule.TICK_SECONDS, 30)
        self.assertEqual(schedule.STATE_FILE, "solidus_schedule_v1.json")

    def test_default_state_path_uses_data_dir(self):
        with mock.patch.dict(os.environ, {"DATA_DIR": "/tmp/xyz"}):
            self.assertEqual(schedule.default_state_path(), Path("/tmp/xyz") / "solidus_schedule_v1.json")


class FiringTests(Base):
    def test_full_week_each_job_once_at_its_time(self):
        # Fresh start Monday 14 Dec 2026 00:00 UTC (winter: London = UTC, New York = UTC-5), run to Sunday night.
        scheduler = self.make()
        self.run_clock(scheduler, utc(2026, 12, 14, 0, 0), utc(2026, 12, 20, 23, 59, 30))
        times = self.sent_times()
        days = [utc(2026, 12, d) for d in range(14, 19)]
        self.assertEqual(times["news"], [d.replace(hour=7) for d in days])
        self.assertEqual(times["london_open"], [d.replace(hour=8) for d in days])
        self.assertEqual(times["new_york_open"], [d.replace(hour=14, minute=30) for d in days])
        self.assertEqual(times["eod"], [d.replace(hour=22, minute=5) for d in days])
        self.assertEqual(times["week_recap"], [utc(2026, 12, 18, 22, 15)])
        self.assertEqual(len(self.rec.sent), 21)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["jobs"]["week_recap"]["date"], "2026-12-18")
        self.assertEqual(state["jobs"]["week_recap"]["status"], "done")

    def test_weekend_does_nothing(self):
        self.seed_state()
        scheduler = self.make()
        self.run_clock(scheduler, utc(2026, 12, 19, 0, 0), utc(2026, 12, 20, 23, 59, 30))
        self.assertEqual(self.rec.sent, [])
        self.assertEqual(self.rec.built, [])

    def test_not_twice_after_restart(self):
        self.seed_state()
        first = self.make()
        self.run_clock(first, utc(2026, 12, 15, 6, 59), utc(2026, 12, 15, 7, 1))
        self.assertEqual([n for n, _ in self.rec.sent], ["news"])
        second = self.make()  # restart: reads the state file
        self.assertFalse(second.fresh)
        self.run_clock(second, utc(2026, 12, 15, 7, 1, 30), utc(2026, 12, 15, 7, 20))
        self.assertEqual([n for n, _ in self.rec.sent], ["news"])

    def test_crash_mid_send_is_not_reposted(self):
        # The date is written before the send: a crash after that never repeats the post.
        self.seed_state({"news": {"date": "2026-12-15", "status": "started", "at": 0}})
        scheduler = self.make()
        self.run_clock(scheduler, utc(2026, 12, 15, 7, 0), utc(2026, 12, 15, 7, 10))
        self.assertEqual(self.rec.sent, [])

    def test_started_is_written_before_send(self):
        self.seed_state()
        seen = []

        async def send(client, post):
            seen.append(json.loads(self.path.read_text(encoding="utf-8"))["jobs"]["news"])
            return 5

        scheduler = self.make(send=send)
        asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 0)))
        self.assertEqual(seen[0]["status"], "started")
        self.assertEqual(seen[0]["date"], "2026-12-15")
        self.assertEqual(scheduler.state["news"]["status"], "done")
        self.assertEqual(scheduler.state["news"]["msg_id"], 5)

    def test_late_is_skipped_not_posted(self):
        self.seed_state()
        scheduler = self.make()
        actions = asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 31)))
        self.assertIn(("news", "skipped"), actions)
        self.run_clock(scheduler, utc(2026, 12, 15, 7, 31, 30), utc(2026, 12, 15, 7, 45))
        self.assertNotIn("news", [n for n, _ in self.rec.sent])
        self.assertNotIn("news", [n for n, _ in self.rec.built])
        self.assertEqual(scheduler.state["news"]["status"], "skipped_late")
        self.assertEqual(scheduler.state["news"]["date"], "2026-12-15")
        # The next day it runs normally.
        self.run_clock(scheduler, utc(2026, 12, 16, 6, 59, 30), utc(2026, 12, 16, 7, 1))
        self.assertEqual([n for n, _ in self.rec.sent], ["news"])

    def test_within_thirty_minutes_still_posts(self):
        self.seed_state()
        scheduler = self.make()
        self.rec.now = utc(2026, 12, 15, 7, 29)
        actions = asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 29)))
        self.assertIn(("news", "posted"), actions)

    def test_fresh_state_does_not_backfill(self):
        self.assertFalse(self.path.exists())
        scheduler = self.make()
        self.assertTrue(scheduler.fresh)
        self.rec.now = utc(2026, 12, 15, 15, 0)
        actions = asyncio.run(scheduler.tick(utc(2026, 12, 15, 15, 0)))
        self.assertEqual(
            sorted(actions), [("london_open", "seeded"), ("new_york_open", "seeded"), ("news", "seeded")]
        )
        self.assertEqual(self.rec.built, [])
        self.assertTrue(self.path.exists())
        self.run_clock(scheduler, utc(2026, 12, 15, 15, 0, 30), utc(2026, 12, 15, 23, 0))
        self.assertEqual([n for n, _ in self.rec.sent], ["eod"])  # later today still posts

    def test_fresh_start_before_any_job_writes_state(self):
        scheduler = self.make()
        asyncio.run(scheduler.tick(utc(2026, 12, 15, 5, 0)))
        self.assertTrue(self.path.exists())
        self.assertFalse(self.make().fresh)

    def test_corrupt_state_counts_as_fresh(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        scheduler = self.make()
        self.assertTrue(scheduler.fresh)
        asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 5)))
        self.assertEqual(self.rec.sent, [])
        self.assertEqual(scheduler.state["news"]["status"], "seeded")

    def test_atomic_write_leaves_no_temp_file(self):
        self.seed_state()
        scheduler = self.make()
        self.rec.now = utc(2026, 12, 15, 7, 0)
        asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 0)))
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), [schedule.STATE_FILE])


class DstTests(Base):
    def first_post(self, start, end, name):
        self.seed_state()
        scheduler = self.make()
        self.run_clock(scheduler, start, end)
        return [t for n, t in self.rec.sent if n == name]

    def test_london_spring_forward(self):
        # BST from Sunday 29 Mar 2026: Monday 30 Mar 07:00 London = 06:00 UTC, 08:00 London = 07:00 UTC.
        self.assertEqual(
            self.first_post(utc(2026, 3, 30, 5, 0), utc(2026, 3, 30, 9, 0), "news"), [utc(2026, 3, 30, 6, 0)]
        )
        self.assertEqual([t for n, t in self.rec.sent if n == "london_open"], [utc(2026, 3, 30, 7, 0)])

    def test_london_fall_back(self):
        # GMT again from Sunday 25 Oct 2026: Friday 23 Oct 06:00 UTC, Monday 26 Oct 07:00 UTC.
        self.assertEqual(
            self.first_post(utc(2026, 10, 23, 5, 0), utc(2026, 10, 26, 8, 30), "news"),
            [utc(2026, 10, 23, 6, 0), utc(2026, 10, 26, 7, 0)],
        )

    def test_new_york_spring_forward_before_london(self):
        # EDT from Sunday 8 Mar 2026 while London is still on GMT: Monday 9 Mar NY 09:30 = 13:30 UTC.
        self.assertEqual(
            self.first_post(utc(2026, 3, 9, 6, 0), utc(2026, 3, 9, 16, 0), "new_york_open"),
            [utc(2026, 3, 9, 13, 30)],
        )
        self.assertEqual([t for n, t in self.rec.sent if n == "news"], [utc(2026, 3, 9, 7, 0)])

    def test_new_york_fall_back(self):
        # EST from Sunday 1 Nov 2026: Friday 30 Oct 13:30 UTC, Monday 2 Nov 14:30 UTC.
        self.assertEqual(
            self.first_post(utc(2026, 10, 30, 12, 0), utc(2026, 11, 2, 16, 0), "new_york_open"),
            [utc(2026, 10, 30, 13, 30), utc(2026, 11, 2, 14, 30)],
        )

    def test_dst_sunday_posts_nothing(self):
        self.seed_state()
        scheduler = self.make()
        self.run_clock(scheduler, utc(2026, 3, 29, 0, 0), utc(2026, 3, 29, 23, 59, 30))
        self.assertEqual(self.rec.sent, [])


class FailureTests(Base):
    def test_raising_builder_does_not_stop_the_loop(self):
        self.seed_state()
        jobs = (
            schedule.Job(
                "bad", dt.time(7, 0), "UTC", schedule.WEEKDAYS, self.rec.builder("bad", raises=True)
            ),
            schedule.Job(
                "empty", dt.time(7, 0), "UTC", schedule.WEEKDAYS, self.rec.builder("empty", result=None)
            ),
            schedule.Job("good", dt.time(7, 1), "UTC", schedule.WEEKDAYS, self.rec.builder("good")),
        )
        clock = [utc(2026, 12, 15, 6, 59, 30)]

        def now():
            self.rec.now = clock[0]
            return clock[0]

        async def sleep(seconds):
            clock[0] += dt.timedelta(seconds=seconds)

        log = mock.Mock()
        with mock.patch.dict(os.environ, {"SOLIDUS_SCHEDULE": "1"}):
            asyncio.run(
                schedule.run_schedule(
                    None,
                    log,
                    object(),
                    state_path=self.path,
                    jobs=jobs,
                    send=self.rec.send,
                    now=now,
                    sleep=sleep,
                    max_ticks=40,
                )
            )
        self.assertEqual([n for n, _ in self.rec.built], ["bad", "empty", "good"])  # each once, no retry
        self.assertEqual([n for n, _ in self.rec.sent], ["good"])
        state = json.loads(self.path.read_text(encoding="utf-8"))["jobs"]
        self.assertEqual(state["bad"]["status"], "build_error")
        self.assertEqual(state["empty"]["status"], "nothing")
        self.assertEqual(state["good"]["status"], "done")
        self.assertTrue(any("bad" in str(c) for c in log.error.call_args_list))

    def test_send_failure_is_marked_done(self):
        self.seed_state()

        async def send_none(client, post):
            return None

        async def send_raise(client, post):
            raise ConnectionError("telegram down")

        for send, status in ((send_none, "send_failed"), (send_raise, "send_error")):
            self.rec.built.clear()
            if self.path.exists():
                self.seed_state()
            scheduler = self.make(send=send)
            self.run_clock(scheduler, utc(2026, 12, 15, 7, 0), utc(2026, 12, 15, 7, 10))
            self.assertEqual(scheduler.state["news"]["status"], status)
            self.assertEqual([n for n, _ in self.rec.built], ["news"])

    def test_state_write_failure_does_not_raise(self):
        self.seed_state()
        scheduler = self.make()
        with mock.patch.object(schedule.os, "replace", side_effect=OSError("disk full")):
            self.rec.now = utc(2026, 12, 15, 7, 0)
            actions = asyncio.run(scheduler.tick(utc(2026, 12, 15, 7, 0)))
        self.assertIn(("news", "posted"), actions)
        # In memory it is still done for today: no repeat in this process.
        self.run_clock(scheduler, utc(2026, 12, 15, 7, 0, 30), utc(2026, 12, 15, 7, 5))
        self.assertEqual([n for n, _ in self.rec.sent], ["news"])

    def test_schedule_off_returns_at_once(self):
        with mock.patch.dict(os.environ, {"SOLIDUS_SCHEDULE": ""}):
            sleep = mock.AsyncMock()
            asyncio.run(schedule.run_schedule(None, mock.Mock(), object(), state_path=self.path, sleep=sleep))
            sleep.assert_not_called()
        self.assertFalse(self.path.exists())


class WiringTests(unittest.TestCase):
    """The real job builders call the spec's functions with the spec's arguments (fake modules)."""

    def test_builders_call_modules(self):
        now = utc(2026, 12, 15, 7, 0)
        day_rows = ["row"]

        class FakeLedger:
            def day(self, date_utc):
                calls.append(("ledger.day", date_utc))
                return day_rows

        ledger = FakeLedger()
        calls = []

        async def build_news(now_utc):
            calls.append(("news", now_utc))
            return Post(text="n")

        async def build_eod(now_utc, led):
            # the rows were read ahead in a thread; eod reads them through the same day() call
            calls.append(("eod", now_utc, led.day(now_utc.date())))
            return Post(text="e")

        def report_day(now_utc):
            return now_utc.date(), False

        def build_session_open(now_utc, led, session):
            calls.append(("session", session, led))
            return Post(text="s")

        def build_week_recap(now_utc, led):
            calls.append(("week", led))
            return Post(text="w")

        fakes = {
            "news": types.SimpleNamespace(build_news=build_news),
            "eod": types.SimpleNamespace(build_eod=build_eod, report_day=report_day),
            "desk": types.SimpleNamespace(
                build_session_open=build_session_open, build_week_recap=build_week_recap
            ),
        }
        with mock.patch.dict(sys.modules, {f"telegram_worker.solidus.{k}": v for k, v in fakes.items()}):
            patches = [mock.patch.object(solidus_pkg, k, v, create=True) for k, v in fakes.items()]
            for p in patches:
                p.start()
            try:
                for job in schedule.JOBS:
                    self.assertIsInstance(asyncio.run(job.builder(now, ledger)), Post)
            finally:
                for p in patches:
                    p.stop()
        self.assertEqual(
            calls,
            [
                ("news", now),
                ("session", "london", ledger),
                ("session", "new_york", ledger),
                ("ledger.day", now.date()),
                ("eod", now, day_rows),
                ("week", ledger),
            ],
        )


class OffLoopTests(unittest.TestCase):
    """S3: the real builders read the ledger in a worker thread, not on the event loop."""

    def test_builders_read_the_ledger_off_the_loop(self):
        from telegram_worker.solidus.ledger import Ledger

        threads = []
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "l.sqlite3")
            try:
                for name in ("day", "week", "open_trades"):
                    real = getattr(ledger, name)

                    def spy(*args, _real=real, _name=name, **kwargs):
                        threads.append((_name, threading.get_ident()))
                        return _real(*args, **kwargs)

                    setattr(ledger, name, spy)
                loop_thread = threading.get_ident()
                now = utc(2026, 12, 18, 22, 15)  # a Friday
                for job in schedule.JOBS:
                    if job.name != "news":
                        asyncio.run(job.builder(now, ledger))
            finally:
                ledger.close()
        self.assertEqual({n for n, _ in threads}, {"day", "week", "open_trades"})
        self.assertTrue(all(ident != loop_thread for _, ident in threads), threads)


class SendAndAlertTests(unittest.TestCase):
    def test_default_send_allows_a_flood_wait_outside_the_guard(self):
        seen = {}

        async def send_post(client, post, **kwargs):
            seen.update(kwargs)
            return 5

        from telegram_worker.solidus import sender

        with mock.patch.object(sender, "send_post", send_post):
            self.assertEqual(asyncio.run(schedule._default_send(None, Post(text="x"))), 5)
        self.assertEqual(seen, {"max_flood_sleep": sender.FLOODWAIT_MAX_SECONDS})

    def test_a_crashing_tick_alerts_the_owner_once_per_window(self):
        from telegram_worker.solidus import alerts

        keys = []
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"SOLIDUS_SCHEDULE": "1"}),
                mock.patch.object(schedule.Scheduler, "tick", side_effect=RuntimeError("boom")),
                mock.patch.object(
                    alerts, "notify_soon", lambda client, log, key, text, **kw: keys.append(key)
                ),
            ):

                async def no_sleep(seconds):
                    return None

                asyncio.run(
                    schedule.run_schedule(
                        object(),
                        mock.Mock(),
                        object(),
                        state_path=Path(tmp) / "s.json",
                        sleep=no_sleep,
                        max_ticks=2,
                    )
                )
        self.assertEqual(keys, ["schedule_crash", "schedule_crash"], "alerts.notify keeps it to one per 12 h")


if __name__ == "__main__":
    unittest.main()
