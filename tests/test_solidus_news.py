"""Solidus daily news post: parsing, New York date filter, DST, caption, card, fetch failure and cache. No network."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from telegram_worker.solidus import emoji, news, theme

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "solidus_ff_calendar.json"

try:
    from PIL import Image

    HAVE_DRAW = True
except Exception:  # the card needs Pillow
    HAVE_DRAW = False


def week() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def event(when: str, impact: str = "High", title: str = "Test event", country: str = "USD") -> dict[str, Any]:
    return {
        "title": title,
        "country": country,
        "date": when,
        "impact": impact,
        "forecast": "1%",
        "previous": "2%",
    }


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class ParseAndFilter(unittest.TestCase):
    def test_fixture_is_a_real_week(self) -> None:
        data = week()
        self.assertGreater(len(data), 50)
        for item in data:
            self.assertTrue({"title", "country", "date", "impact", "forecast", "previous"} <= set(item))

    def test_tuesday_keeps_the_two_high_ppi_events(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 15, 12, 0))
        self.assertEqual([r["title"] for r in rows], ["Core PPI m/m", "PPI m/m"])
        for row in rows:
            self.assertEqual((row["impact"], row["ny_time"], row["utc_time"]), ("High", "08:30", "13:30"))
        self.assertEqual((rows[0]["forecast"], rows[0]["previous"]), ("0.2%", "0.3%"))

    def test_only_usd_high_and_medium(self) -> None:
        data = week()
        for day in range(13, 20):
            for row in news.todays_events(data, utc(2026, 12, day, 15, 0)):
                self.assertIn(row["impact"], ("High", "Medium"))
        # Thursday: Philly Fed is the only USD medium, the low ones are dropped
        rows = news.todays_events(data, utc(2026, 12, 17, 15, 0))
        self.assertEqual(
            [(r["title"], r["impact"]) for r in rows], [("Philly Fed Manufacturing Index", "Medium")]
        )
        non_usd_high = [e for e in data if e["country"] != "USD" and e["impact"] == "High"]
        kept = {r["title"] for d in range(13, 20) for r in news.todays_events(data, utc(2026, 12, d, 15, 0))}
        for item in non_usd_high:
            usd_same = any(e["country"] == "USD" and e["title"] == item["title"] for e in data)
            if not usd_same:
                self.assertNotIn(item["title"], kept)

    def test_monday_fixture_is_an_empty_day(self) -> None:
        # Monday 14 Dec has only a low impact USD speaker
        self.assertEqual(news.todays_events(week(), utc(2026, 12, 14, 21, 59)), [])

    def test_bad_items_are_skipped(self) -> None:
        data = [
            None,
            "x",
            {"country": "USD", "impact": "High", "date": "not a date"},
            event("2026-12-15T08:30:00-05:00"),
        ]
        self.assertEqual(len(news.todays_events(data, utc(2026, 12, 15, 12))), 1)
        self.assertEqual(news.todays_events({"not": "a list"}, utc(2026, 12, 15, 12)), [])

    def test_sorted_by_time_high_first(self) -> None:
        data = [
            event("2026-12-15T10:00:00-05:00", "Medium", "Late"),
            event("2026-12-15T08:30:00-05:00", "Medium", "A medium"),
            event("2026-12-15T08:30:00-05:00", "High", "Z high"),
        ]
        rows = news.todays_events(data, utc(2026, 12, 15, 12))
        self.assertEqual([r["title"] for r in rows], ["Z high", "A medium", "Late"])


class NewYorkDates(unittest.TestCase):
    def test_event_at_0030_ny_belongs_to_that_ny_day(self) -> None:
        data = [event("2026-12-15T00:30:00-05:00", title="Early")]  # 05:30 UTC on the 15th
        # 04:00 UTC on the 15th is still 23:00 on the 14th in New York
        self.assertEqual(news.ny_date(utc(2026, 12, 15, 4, 0)), date(2026, 12, 14))
        self.assertEqual(news.todays_events(data, utc(2026, 12, 15, 4, 0)), [])
        rows = news.todays_events(data, utc(2026, 12, 15, 6, 0))
        self.assertEqual((rows[0]["ny_time"], rows[0]["utc_time"]), ("00:30", "05:30"))

    def test_late_ny_event_stays_on_its_ny_day_though_utc_is_next_day(self) -> None:
        data = [event("2026-12-14T23:30:00-05:00", title="Late")]  # 04:30 UTC on the 15th
        self.assertEqual(len(news.todays_events(data, utc(2026, 12, 14, 20))), 1)
        self.assertEqual(news.todays_events(data, utc(2026, 12, 15, 12)), [])

    def test_dst_safe_conversion(self) -> None:
        # US clocks go forward on Sun 14 Mar 2027: EST (-5) before, EDT (-4) after
        before = news.todays_events([event("2027-03-12T13:30:00+00:00")], utc(2027, 3, 12, 15))
        after = news.todays_events([event("2027-03-15T12:30:00+00:00")], utc(2027, 3, 15, 15))
        self.assertEqual((before[0]["ny_time"], before[0]["utc_time"]), ("08:30", "13:30"))
        self.assertEqual((after[0]["ny_time"], after[0]["utc_time"]), ("08:30", "12:30"))
        # the feed's own offset is honoured
        edt = news.todays_events([event("2027-03-15T08:30:00-04:00")], utc(2027, 3, 15, 15))
        self.assertEqual(edt[0]["utc_time"], "12:30")
        # ny_date across the DST night
        self.assertEqual(news.ny_date(utc(2027, 3, 14, 4, 30)), date(2027, 3, 13))
        self.assertEqual(news.ny_date(utc(2027, 3, 15, 3, 30)), date(2027, 3, 14))

    def test_naive_now_is_treated_as_utc(self) -> None:
        self.assertEqual(news.ny_date(datetime(2026, 12, 15, 4, 0)), date(2026, 12, 14))

    def test_week_start_is_sunday(self) -> None:
        self.assertEqual(news.week_start(date(2026, 12, 13)), date(2026, 12, 13))
        self.assertEqual(news.week_start(date(2026, 12, 19)), date(2026, 12, 13))
        self.assertEqual(news.week_start(date(2026, 12, 20)), date(2026, 12, 20))


class Caption(unittest.TestCase):
    def test_busy_caption_lists_high_events_and_one_news_line(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 15, 12))
        text, entities = news.build_caption(rows, date(2026, 12, 15))
        lines = text.splitlines()
        self.assertEqual(lines[0], "📣 USD NEWS TODAY | Tue 15 Dec 2026")
        self.assertIn("🔴 08:30 NY  Core PPI m/m", lines)
        self.assertIn("🔴 08:30 NY  PPI m/m", lines)
        self.assertEqual(text.count(news.NEWS_LINE), 1)
        self.assertTrue(text.endswith("⚠️ NOT FINANCIAL ADVICE\n⭐ t.me/SolidusEngine"))
        self.assertNotIn("—", text)
        self.assertNotIn("pause", text.lower())
        self.assertLessEqual(news._utf16(text), 1024)
        spans = {
            text.encode("utf-16-le")[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le")
            for e in entities
        }
        self.assertTrue({"USD NEWS TODAY", "Core PPI m/m", "08:30 NY", theme.DISCLAIMER} <= spans)

    def test_mixed_day_counts_the_mediums(self) -> None:
        rows = [
            {"title": "CPI m/m", "impact": "High", "ny_time": "08:30"},
            {"title": "Philly Fed", "impact": "Medium", "ny_time": "08:30"},
            {"title": "UoM", "impact": "Medium", "ny_time": "10:00"},
        ]
        text, _ = news.build_caption(rows, date(2026, 12, 15))
        self.assertIn("08:30 NY  CPI m/m", text)
        self.assertNotIn("Philly Fed", text)
        self.assertIn("Plus 2 medium impact events on the card.", text)

    def test_medium_only_day(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 18, 15))
        text, _ = news.build_caption(rows, date(2026, 12, 18))
        self.assertIn("No high impact USD news today. Medium impact:", text)
        self.assertIn("⚫️ 10:00 NY  Revised UoM Consumer Sentiment", text)
        self.assertIn(news.NEWS_LINE, text)

    def test_empty_caption(self) -> None:
        text, _ = news.build_caption([], date(2026, 12, 14))
        self.assertIn("No high or medium impact USD news today.", text)
        self.assertNotIn(news.NEWS_LINE, text)
        self.assertTrue(text.endswith("NOT FINANCIAL ADVICE\n⭐ t.me/SolidusEngine"))

    def test_every_emoji_is_animated_custom(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 15, 12))
        _, entities = news.build_caption(rows, date(2026, 12, 15), object())
        ids = [e.document_id for e in entities if hasattr(e, "document_id")]
        self.assertEqual(ids, [emoji.SLOTS[s][1] for s in ("NEWS", "HIGH", "HIGH", "NOTE", "BRAND")])


class FetchAndCache(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / news.CACHE_NAME
        self.logs: list[str] = []
        patcher = mock.patch.object(news, "RETRY_PAUSE", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def build(self, now: datetime) -> Any:
        return run(news.build_news(now, log=self.logs.append, cache_path=self.cache))

    def test_fetch_failure_returns_none_after_one_retry(self) -> None:
        with mock.patch.object(news, "_download", side_effect=OSError("timed out")) as dl:
            self.assertIsNone(self.build(utc(2026, 12, 15, 12)))
        self.assertEqual(dl.call_count, 2)
        self.assertTrue(any("[SOLIDUS NEWS]" in line for line in self.logs))
        self.assertFalse(self.cache.exists())

    def test_retry_then_success_writes_cache(self) -> None:
        with mock.patch.object(news, "_download", side_effect=[OSError("429"), week()]) as dl:
            post = self.build(utc(2026, 12, 15, 12))
        self.assertEqual(dl.call_count, 2)
        self.assertIsNotNone(post)
        self.assertIn("Core PPI m/m", post.text)
        self.assertEqual(post.name, "news-2026-12-15")
        blob = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(len(blob["events"]), len(week()))

    def test_html_answer_counts_as_failure(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"<html>Request Denied</html>"
        with mock.patch.object(news.urllib.request, "urlopen", return_value=response) as op:
            self.assertIsNone(self.build(utc(2026, 12, 15, 12)))
        self.assertEqual(op.call_count, 2)
        self.assertEqual(op.call_args.kwargs.get("timeout"), news.FETCH_TIMEOUT)

    def write_cache(self, fetched: datetime, events: Any = None) -> None:
        blob = {"fetched_at": fetched.timestamp(), "events": week() if events is None else events}
        self.cache.write_text(json.dumps(blob), encoding="utf-8")

    def test_fresh_cache_is_reused(self) -> None:
        self.write_cache(utc(2026, 12, 15, 8))
        with mock.patch.object(news, "_download", side_effect=AssertionError("no network")) as dl:
            post = self.build(utc(2026, 12, 15, 13, 59))
        dl.assert_not_called()
        self.assertIn("PPI m/m", post.text)

    def test_cache_older_than_6h_is_refetched(self) -> None:
        self.write_cache(utc(2026, 12, 15, 5), events=[])
        with mock.patch.object(news, "_download", return_value=week()) as dl:
            post = self.build(utc(2026, 12, 15, 11, 1))
        dl.assert_called_once()
        self.assertIn("PPI m/m", post.text)

    def test_cache_from_last_week_is_refetched(self) -> None:
        # Sat 19 Dec 22:00 NY cache, read Sun 20 Dec 01:00 NY: under 6 h but a new Forex Factory week
        self.write_cache(utc(2026, 12, 20, 3))
        with mock.patch.object(news, "_download", return_value=[]) as dl:
            self.build(utc(2026, 12, 20, 6))
        dl.assert_called_once()

    def test_corrupt_cache_is_ignored(self) -> None:
        self.cache.write_text("{not json", encoding="utf-8")
        with mock.patch.object(news, "_download", return_value=week()) as dl:
            self.assertIsNotNone(self.build(utc(2026, 12, 15, 12)))
        dl.assert_called_once()

    def test_render_failure_still_posts_text(self) -> None:
        self.write_cache(utc(2026, 12, 15, 10))
        with mock.patch.object(news, "render_card", side_effect=RuntimeError("no fonts")):
            post = self.build(utc(2026, 12, 15, 12))
        self.assertIsNone(post.image_png)
        self.assertIn("PPI m/m", post.text)

    def test_empty_day_post(self) -> None:
        self.write_cache(utc(2026, 12, 14, 18))
        post = self.build(utc(2026, 12, 14, 21))
        self.assertEqual(post.name, "news-2026-12-14-empty")
        self.assertIn("No high or medium impact USD news today.", post.text)


def drawn_texts(rows: list[dict[str, Any]], day: date) -> tuple[bytes, list[str], list[str]]:
    """Render the card and record every text drawn (plain lines, and joined runs)."""
    from telegram_worker.solidus import cards

    texts: list[str] = []
    runs: list[str] = []
    real_text, real_runs = cards.draw_text, cards.draw_runs

    def text(img: Any, xy: Any, value: Any, **kw: Any) -> int:
        texts.append(str(value))
        return real_text(img, xy, value, **kw)

    def run_(img: Any, xy: Any, pieces: Any, **kw: Any) -> int:
        runs.append("".join(p[0] for p in pieces))
        return real_runs(img, xy, pieces, **kw)

    with mock.patch.object(cards, "draw_text", text), mock.patch.object(cards, "draw_runs", run_):
        png = news.render_card(rows, day)
    return png, texts, runs


def size_of(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as image:
        return image.size


@unittest.skipUnless(HAVE_DRAW, "Pillow is not installed")
class Card(unittest.TestCase):
    def test_tuesday_card_fits_its_rows(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 15, 12))
        png, texts, runs = drawn_texts(rows, date(2026, 12, 15))
        self.assertTrue(png.startswith(b"\x89PNG"))
        width, height = size_of(png)
        self.assertEqual(width, news.WIDTH)
        self.assertLess(height, 800)  # two events: a short card, no empty table space
        # the time once for the two 08:30 events, UTC small under it; no header row, no legend
        self.assertEqual(texts.count("08:30"), 1)
        self.assertEqual(texts.count("13:30 UTC"), 1)
        self.assertIn("Core PPI m/m", texts)
        self.assertIn("Forecast  0.2%     Previous  0.3%", runs)
        for gone in ("NY", "UTC", "EVENT", "IMPACT", "FORECAST", "PREVIOUS", "High", "Medium"):
            self.assertNotIn(gone, texts)

    def test_impact_dots_filled_for_high_hollow_for_medium(self) -> None:
        from telegram_worker.solidus import cards

        rows = [
            {"title": "CPI m/m", "impact": "High", "ny_time": "08:30", "utc_time": "13:30", "forecast": "",
             "previous": ""},
            {"title": "UoM", "impact": "Medium", "ny_time": "10:00", "utc_time": "15:00", "forecast": "",
             "previous": "55.7"},
        ]  # fmt: skip
        calls: list[bool] = []
        real = cards.dot

        def dot(img: Any, cx: float, cy: float, r: float, **kw: Any) -> None:
            calls.append(kw.get("filled", True))
            real(img, cx, cy, r, **kw)

        with mock.patch.object(cards, "dot", dot):
            png, texts, runs = drawn_texts(rows, date(2026, 12, 15))
        self.assertEqual(calls, [True, False])
        self.assertEqual(runs, ["Previous  55.7"])  # empty forecast left out; both empty: no line at all
        self.assertEqual(texts.count("08:30"), 1)
        self.assertEqual(texts.count("10:00"), 1)

    def test_busy_day_stays_within_the_full_card(self) -> None:
        rows = news.todays_events(week(), utc(2026, 12, 15, 12))
        png, texts, _ = drawn_texts(rows * 8, date(2026, 12, 15))
        width, height = size_of(png)
        self.assertEqual(width, news.WIDTH)
        self.assertLessEqual(height, news.HEIGHT)
        self.assertGreater(height, news.HEIGHT - news.ROW_H)  # filled to the cap, then "+N more"
        more = [t for t in texts if t.endswith(" more")]
        self.assertEqual(len(more), 1)
        shown = texts.count("Core PPI m/m") + texts.count("PPI m/m")
        self.assertEqual(int(more[0][1:].split()[0]) + shown, 16)

    def test_empty_card_is_small_with_one_sentence(self) -> None:
        png, texts, _ = drawn_texts([], date(2026, 12, 14))
        self.assertEqual(size_of(png), (news.WIDTH, news.EMPTY_HEIGHT))
        self.assertIn(news.EMPTY_LINE, texts)
        self.assertEqual(len([t for t in texts if t.startswith("No ")]), 1)

    def test_many_rows_still_render(self) -> None:
        rows = [
            {
                "title": "A very long event name that will not fit in its column at all " * 2,
                "impact": "High" if i % 2 else "Medium",
                "ny_time": "08:30",
                "utc_time": "13:30",
                "forecast": "",
                "previous": "0.1%",
            }
            for i in range(30)
        ]
        png = news.render_card(rows, date(2026, 12, 15))
        self.assertTrue(png.startswith(b"\x89PNG"))
        width, height = size_of(png)
        self.assertEqual(width, news.WIDTH)
        self.assertLessEqual(height, news.HEIGHT)


if __name__ == "__main__":
    unittest.main()
