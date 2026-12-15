# Solidus package: production safety review (14 Dec 2026)

Reviewer: G10 (independent; did not write the code). Scope: the working tree on branch
`solidus-engine-20261214` against `origin/main` at about 23:15 on 14 Dec 2026: the one hook in
`telegram_worker/worker_fixed.py`, all of `telegram_worker/solidus/`, `tests/test_solidus_*.py`,
`tests/fixtures/solidus_ff_calendar.json`, `scripts/solidus_backfill.py`, `docs/SOLIDUS_SPEC.md` and
`docs/solidus_previews/`. `scripts/solidus_backfill.py` and `docs/solidus_previews/backfill/` appeared while
the review was running; they are included as they stood then. Nothing was fixed; this is review only.

## Verdict

**GO for a first deploy with the switch off** (`SOLIDUS_ENABLED` unset). No blocker found: with the switch
off the change imports two small stdlib-only modules, logs one line and does nothing else.

**NOT YET for switching it on.** Fix S2, S3, S4 and S9 first; S1 before or with the merge so CI does not get a
second red test. The rest can follow.

Conditions for the switch-off deploy:
- Commit only the Solidus files and the hook. Do not use `git add -A`: two untracked root files that predate
  this work (`dar-daniel-debug.txt`, `skills-combined.txt`) contain credential-like keywords (see N9).
- Know that CI on `main` is already red since 11 Dec (run 48821916857, `test_vip_chart_photo`: no Pillow on
  the runner), and this change adds a second test with the same fault (S1).

## Checks run

| Check | Result |
|---|---|
| `git diff origin/main --stat` | 1 existing file changed: `telegram_worker/worker_fixed.py`, +6 lines (the hook) |
| `python scripts/check_forwarding_contracts.py` | PASS (67 files compiled, 17 routes, ALT watch paths cover all 32 ALT modules) |
| AST import scan from `alt_worker` (the contract script's own scanner) | ALT imports no `telegram_worker.solidus` module |
| `ast.parse(..., feature_version=(3, 13))` on every new file | parses (no 3.14-only syntax) |
| `python -m unittest discover -s tests -p "test_solidus_*.py"` (3.14, Pillow and matplotlib present) | 173 tests OK |
| `python -m unittest discover -s tests` (whole suite, local) | 586 tests OK |
| Solidus tests with Pillow, matplotlib, numpy and websockets blocked (as on the CI runner) | 1 error: `test_solidus_chart` cannot import `PIL` (S1); others pass or skip |
| `black --check --skip-magic-trailing-comma -l 110 telegram_worker scripts tests` | pass (116 files unchanged) |
| `pyflakes` on the Solidus package, backfill script, Solidus tests, `worker_fixed.py` | clean |
| Probe: `main.start()` with the switch off | 4.1 ms, no task created, no file or folder created, only `solidus`, `solidus.main`, `solidus.config` imported, no matplotlib, Pillow, numpy or sqlite3 |
| Probe: event-loop lag while a Solidus chart renders in its thread | cold render 1.0 s with worst loop lag 24 ms; warm render 0.21 s, worst lag 9 ms |
| Probe: SQLite error between an accepted send and `record_signal` | the same signal is sent twice (S2) |
| Probe: a `source="backfill"` signal | counted by `Ledger.day()` and `Ledger.week()` (S4) |
| Probe: `eod.report_day()` at 22:05 UTC | returns today with `complete=False`, so the daily post says "Today so far" (S8) |
| Telethon 1.45.0 source read | updates are dispatched one task per update (`client/updates.py:284-291`, `sequential_updates=False` default, `worker_fixed.py:238`); an int chat filter resolves with no network call (`events/common.py`, `_into_id_set`) |

Check outputs and the probe scripts are in
`orchestration-runs/20261214-225919-solidus-channel/agents/G10/`.

## Answers to the six questions

**1. Switch off: does anything the MAIN worker does today change?** No, apart from the restart every deploy
causes. The hook (`worker_fixed.py:1168-1173`) is a try/except around `start_solidus`; `main.start`
(`solidus/main.py:30-35`) imports only `config` (stdlib `os`), logs `[SOLIDUS OFF]` once and returns. No
handler is added, no task created, no file or folder written (`_data_dir` and the ledger are only reached when
enabled), and the shared shutdown drain is untouched: `SENDS` registers its hook only on the first
`sending()` call (`state_store.py:59-61`), which never happens. `[SOLIDUS OFF]` matches no health-monitor
pattern, so no alert. Measured cost: 4.1 ms, run after the SamGtrades relay starts and before owner routes.

**2. Switch on: can a Solidus failure crash, block or slow existing routes, the SamGtrades relay or the
shutdown drain?** Not crash: every entry point catches and logs (hook, `main.start`, `run_relay`,
`CatchUp.run`, `on_new_message`, `run_schedule`, `Scheduler.tick`, builders). Not block other routes: Telethon
gives each update its own task, the relay's `asyncio.Lock` only serialises Solidus intake messages, and every
await is bounded (chart 20 s, chart fetch 12 s, render 15 s, flood waits at most 121 s twice per send, schedule
build 120 s and send 180 s, news download 10 s per socket operation). The one unbounded await is
`SENDS.sending()` after SIGTERM, which is intended. Ways it can still touch them, all bounded:
- every ledger call is synchronous SQLite on the event loop with a 30 s busy timeout (S3);
- chart rendering in a thread holds the GIL in bursts (measured 9 to 24 ms loop lag, no route impact);
- a Solidus flood-wait sleep inside `SENDS.sending()` makes the shared SIGTERM drain run its full 2 s (S7);
- the Solidus chart and the SamGtrades chart change matplotlib's process-wide rcParams under two different
  locks (S6);
- Solidus sends share the KratosFX account's Telegram rate limits with the paying routes (N4, N12).
Thread use: chart import, chart render, EOD card, news download and news card run in `asyncio.to_thread`
(default executor, at most one or two at a time); the ledger is used from the loop thread only.

**3. Double posts or wrong chat.** Catch-up plus live push: safe (one lock, `seen_source` checked inside it,
`mark_source` written with no await after the send). Restart mid-send of a signal: safe on a normal SIGTERM
(no await between the accepted send and `record_signal`, `relay.py:206-207`), but a ledger error there causes a
second post (S2), and a hard kill during a slow photo upload can too (N2). Updates are at most once: a failed
update reserved in the ledger is lost after a restart (S5). Schedule: the job date is written before sending,
a lost or corrupt state file starts "fresh" and never backfills, so no double daily post. Two workers: ALT
never imports the package (AST scan), Railway deploys do not overlap. Wrong chat: every send goes to
`config.dest_chat()` and replies only to ids from the Solidus ledger; the only path to a wrong chat is a wrong
`SOLIDUS_DEST_CHAT` value, which nothing checks (N3). ALT watch paths and
`scripts/check_forwarding_contracts.py` need no change; MAIN's `**` watch already covers the new files.

**4. Secrets.** None read, logged or written. Env reads are `SOLIDUS_ENABLED`, `SOLIDUS_SCHEDULE`,
`SOLIDUS_SOURCE_CHAT`, `SOLIDUS_DEST_CHAT`, `SOLIDUS_EMOJI_*` and `DATA_DIR`. Logs carry chat ids, the
intake chat title and exception text. Files written: the ledger, the catch-up checkpoint, the schedule state and
the Forex Factory cache, all on the volume.

**5. Honesty rules.** No invented people, staff, analysts, member counts, testimonials or win rates in any
template (formatter, desk, eod, news, chart, cards, backfill). Daily numbers come from the ledger. The backfill
is labelled "theoretical engine results on OANDA candles, not live trades"; its summary recomputes (10
signals, 6 filled, 4 cancelled, net +4.6R and +274.7 pips from previews 000 to 031). Two gaps: backfill rows
would enter the live daily and weekly numbers unlabelled if the backfill is written into the production ledger
(S4), and live results are labelled "Engine results" while the same kind of result is called "theoretical" in
the backfill (N10).

**6. Existing files touched.** Only `telegram_worker/worker_fixed.py` (the 6-line hook). Everything else is
new and untracked.

## Findings

### Blockers (switch-off deploy)

None.

### Should fix

**S1. New chart test breaks CI the same way an older test already does.**
`tests/test_solidus_chart.py:20` imports `PIL` at module level with no guard. The CI job installs only
telethon, black, pyflakes, mypy and coverage (`.github/workflows/forwarding-safety.yml:39`), so the module fails
to import and the suite errors. Reproduced locally with Pillow blocked
(`agents/G10/tests_solidus_ci_sim.txt`). CI on `main` is already red for the identical reason in
`tests/test_vip_chart_photo.py:23` (run 48821916857, 11 Dec), so the safety gate is not working today.
Smallest fix: wrap the import in try/except and skip the module when Pillow is missing (as the eod and news
tests do), or add `Pillow` to the CI install line (a workflow change, lead's call). Fixing the CI line also
turns `main` green again.

**S2. A ledger error right after a successful send posts the signal twice.**
`solidus/relay.py:207` (`record_signal` after the send) is not guarded. If it raises (for example
`sqlite3.OperationalError: database is locked`, disk full), `handle` propagates the error, `mark_source` is
skipped (`relay.py:131-132`), the next catch-up pass finds no ref in the ledger and sends again. Reproduced:
`agents/G10/probe_output.txt` section 5 shows two sends of `signal_1797283260000S`. Smallest fix: once
`dest_id` is known, catch any exception from `record_signal`, keep the ref in an in-memory "sent" set checked by
`_signal`, log `[SOLIDUS RECORD FAILED]`, retry the write on the next pass, and return POSTED.

**S3. SQLite busy timeout of 30 s on the shared event loop.**
`solidus/ledger.py:166` opens the connection with `timeout=30` and every method runs on the loop thread. If the
file is ever write-locked by another connection (for example `scripts/solidus_backfill.py --ledger` pointed at
the live file over `railway ssh`), each Solidus write freezes the whole worker, every route included, for up to
30 s. Smallest fix: `timeout=2` (the relay already retries on the next pass; with S2 fixed this is safe).

**S4. Backfill trades would be counted as live results, unlabelled.**
`scripts/solidus_backfill.py:419-431` writes the 10 theoretical signals with `source="backfill"` and their real
engine times (14 Dec 2026, the week the channel goes live). `Ledger._rows`, `day`, `week` and `open_trades`
(`solidus/ledger.py:228-275`) do not filter by source, so the Friday week recap (`solidus/desk.py:173-224`,
"Engine results, all signals counted"), the session notices and an EOD for that day would include them with no
"theoretical" label. Reproduced: probe section 4. Smallest fix: add `AND source != 'backfill'` to the three
queries, or decide never to run `--ledger` against the production ledger and say so in the script.

**S5. A failed update can be lost for good after a restart.**
`solidus/relay.py:232` reserves `(ref, kind)` in the ledger before sending; the retry marker is only the
in-memory `self.unsent` (`relay.py:122`). A TP or SL whose send fails and is followed by a deploy before the
retry succeeds is never posted (the retry sees the reservation and logs `[SOLIDUS DUPLICATE UPDATE]`). It is never
posted twice, so this is a missed-update risk, not a duplicate. Smallest fix: after a successful send store its
`dest_msg_id` on the update row, and treat a row with `dest_msg_id IS NULL` whose intake message is not marked
seen as retryable. Lead decision: this trades a small duplicate risk on a hard kill for no lost updates.

**S6. matplotlib settings shared with the paying-channel chart under two different locks.**
`solidus/chart.py:45` and `:201` use `rc_context` under Solidus's own `_LOCK`; `vip_signal_chart.py:56` and
`:206` do the same under a different lock. `rc_context` saves and restores all rcParams, so if both render at the
same moment one can restore `lines.scale_dashes` while the other is drawing, changing the dashed target lines
on the Exposed VIP chart. Rare (needs a SamGtrades and a Solidus signal within about a second) and cosmetic.
Smallest fix: render under `vip_signal_chart._LOCK` (read-only import, allowed by the spec).

**S7. Flood-wait sleeps hold the shared shutdown counter.**
`solidus/sender.py:105` wraps the whole send, including `_with_floodwait`'s `asyncio.sleep` of up to 121 s
(`sender.py:45-55`), in `SENDS.sending()`. On SIGTERM the shared drain (`state_store.py:70-75`) then always runs
its full 2 s even when the paying routes' sends finished at once, leaving less of Railway's 3 s for the
`message_map.json` snapshot (`state_store.py:243-248`). Bounded, no crash, but it touches the drain every route
depends on. Smallest fix: enter `SENDS.sending()` around each attempt only, and sleep outside it.

**S8. The daily "end of day" post always says "Today so far".**
The job runs at 22:05 UTC (`solidus/schedule.py:84`), but `eod.report_day` (`solidus/eod.py:24`, `:67-72`) only
reports a complete day before 03:00 UTC, so the post is titled "Today so far" with "Net R so far" every day, and
signals after 22:05 UTC never appear in any daily post. Not a safety issue, but every daily post will look
unfinished. Smallest fix: call `build_eod(now, ledger, day=now.date())` from the job and decide the cut-off, or
move the job to just after 00:00 UTC.

**S9. Solidus failures reach no one.**
None of `[SOLIDUS SEND FAILED]`, `[SOLIDUS SIGNAL NOT SENT]`, `[SOLIDUS GAVE UP]`, `[SOLIDUS RELAY STOPPED]` or
`[SOLIDUS SCHEDULE] ... failed` match a health-monitor pattern (`health_monitor.py:49-62`), and `log.error`
without a traceback is ignored (`health_monitor.py:191`). An access error stops the relay with `RETRY=False`
(`solidus/relay.py:522-524`) until the next deploy, silently. Only flood waits of 60 s or more alert, because
`[SOLIDUS FLOODWAIT] label=... wait=Ns` matches `health_monitor.py:56`. Smallest fix: log
`[SOLIDUS RELAY STOPPED]` and `[SOLIDUS GAVE UP]` with `log.exception` or add patterns for them (the pattern
change is an edit to an existing file and needs the lead).

### Notes

**N1. Photo failure falls back to text immediately** (`solidus/relay.py:198-202`). If Telegram had accepted the
photo but the call still raised, members get the signal twice. Rare (Telethon reuses the random_id on its own
retries) and the SamGtrades relay does the same (`samgtrades_relay.py:392`).

**N2. Hard kill during a slow photo upload.** If the 2 s drain ends while a photo is still uploading and
Telegram accepts it just before the process dies, the restart re-posts it if the alert is under 10 minutes old.
Same exposure as the SamGtrades relay.

**N3. No check on the destination.** `solidus/config.py:32-34` uses any `SOLIDUS_DEST_CHAT`. A typo that points
at a paying chat would post Solidus signals there. Smallest fix: refuse (log and idle) when the destination is a
destination in `route_table.py`, or accept only the one known channel id.

**N4. Extra API calls on the shared account.** The catch-up reads the intake chat every 30 s
(`solidus/relay.py:376-378`): two more history requests a minute. Negligible next to the existing watchdogs.

**N5. Long lock holds stay inside Solidus.** Worst case a signal holds the relay lock about 10 minutes (chart
20 s plus two sends each with up to two 121 s flood waits). Only later Solidus intake messages wait; other
routes do not (one task per update in Telethon).

**N6. Timed-out renders keep running.** `asyncio.wait_for` cannot stop a thread (`solidus/chart.py:341`); a stuck
render would keep `chart._LOCK` and later renders would queue behind it. matplotlib does not hang in practice.

**N7. Ledger default path differs.** `solidus/ledger.py:46` defaults to `/data`, the worker to `./data`. Unused
in production (`main.start` passes the path), harmless.

**N8. Architecture doc not updated.** `docs/ARCHITECTURE.md` does not list the Solidus job, its env vars or its
volume files (`solidus_ledger.sqlite3` with `-wal`/`-shm`, `solidus_relay_catchup_v1.json`,
`solidus_schedule_v1.json`, `solidus_ff_week.json`). Docs only.

**N9. Two untracked root files.** `dar-daniel-debug.txt` (6 Nov) and `skills-combined.txt` (16 Nov) predate
this work, are not git-ignored, and contain credential-like keywords (counted, not read or printed). Keep them
out of the commit.

**N10. Labels.** Live EOD and recap say "Engine results"; the backfill calls the same kind of figure
"theoretical ... not live trades". Live engine outcomes are not executed trades either (fills assumed at the
limit price). Lead to decide whether the live label should say so. Smaller wording points: the news caption
says "Plus N medium impact events on the card" even when the card failed and the post is text only
(`solidus/news.py:296-298`, `:407-410`); the desk line "Signals post here as soon as the engine prints them"
(`solidus/desk.py:24`) is not true for alerts older than 10 minutes, which are recorded but not posted.

**N11. Personal paths in a committed script.** `scripts/solidus_backfill.py:48-50` hard-codes
`C:/Users/zammi/Projects/samg-replica`. Works only on that PC and puts the Windows user name in the repo.

**N12. Backfill sending is not built yet.** The plan is 33 posts on the shared KratosFX account. Whoever sends it
must pace the sends (and record each id) so a flood wait does not hit the paying routes and a rerun does not post
it twice.

## What I could not check

- Real Telegram behaviour (flood limits, photo upload times, the intake bot's exact text): no network writes or
  Telegram calls were made.
- Python 3.13 runtime: tests ran on 3.14.7; 3.13 was checked by grammar only (`feature_version=(3, 13)`).
- Railway's current watch-path settings: compared with `ALT_WATCH_PATHS` in the contract script and the
  architecture doc only.
- Whether the backfill's "TP2 then stopped" outcome is right: the silent stop sends no message, so it is not in
  the previews; the totals recompute from the visible posts.
- The Forex Factory feed live (the news tests use the fixture).
