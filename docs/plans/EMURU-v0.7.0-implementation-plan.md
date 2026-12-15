# EMURU v0.7.0 implementation plan

**In progress.** Ticket 01 added read-only planning with [offline coverage](../../tests/telegram/test_daily_planning.py).
Ticket 02 passed [native host qualification](../releases/v0.7.0-local-stt.md).
Tickets 03 and 04 added private voice intake and typed approval for project proposals.
Ticket 05 passed controlled recovery on pinned Hermes. Ticket 06 owns gateway activation and guarded owner delivery. See the [recovery findings](#recovery-findings).

## Destination

The owner can plan from current notes, make the same project or task request by text or voice, and receive one-shot reminders and one daily brief in private Telegram. Only today's missed occurrences may be delivered.

## Decisions and order

1. [Reuse on-demand planning](#reuse-on-demand-planning) from v0.5.0. Verify the baseline before extending it.
2. After stable execution, [qualify voice](#qualify-voice) and [prove cron recovery](#prove-cron-recovery) independently.
3. [Enable owner delivery](#enable-owner-delivery) for reminders, then schedule the same brief. Keep unattended delivery disabled until recovery and destination checks pass.

## Reuse on-demand planning

Start with the existing read-only vault tools and project status. The [daily briefing fixture](../../tests/fixtures/hermes-vault/10_Projects/Daily-briefing.md) demonstrates linked tasks and next actions. It does not prove a working planner. If the v0.5.0 flow is absent, record the prerequisite gap. Do not build a parallel planner.

Adapt [obsidian-second-brain](https://github.com/eugeniughelbur/obsidian-second-brain/blob/main/SKILL.md) daily planning, task review and unfinished work carry-forward. Apply [brainstack](https://github.com/criptogus/brainstack) deduplication and conflict detection while reading. Preserve source references. Never change notes during a brief.

Show overdue and current open tasks, commitments in the next 24 hours, project next actions and operational blockers. Distinguish an unavailable source from an empty result. Label **Stored facts** with note or status references. Label proposed priorities and advice **Suggestions**. Check with linked duplicates, completed tasks, conflicting notes and missing dates.

## Qualify voice

Verify the host against [the pinned Hermes revision](../../infra/hermes/runtime-lock.json). First exercise native Telegram voice handling with local `faster-whisper`, explicit `stt.provider=local` and no cloud fallback. Check actual provider selection, a known utterance, silence and unavailable local STT. Stop on failure before considering a wrapper, installation or provider change.

- Align `infra/hermes/telegram-settings.json`, `src/emuru/telegram/queue.py` and `src/emuru/hermes/profile.py`. Admit only fresh private owner voice notes in addition to existing allowed inputs. Reject mixed media, forwarded voice, files and generic audio before retrieval. Keep owner, bot, age and duplicate checks.
- In `src/emuru/telegram/native.py`, scope `getFile` to the admitted voice file. Reuse Hermes Telegram media handling and `gateway/run_inbound.py` transcription. Preserve the update identity and voice origin through `TelegramWorker.once`, `route` and `_execute`. Both routing and project handling currently expect text. Avoid a second dispatch or a second transcription.
- Apply existing text limits and approval checks. Spoken approval or control language cannot authorize sensitive effects. Require typed confirmation for sensitive requests originating by voice. Empty or failed STT requests a retry without acting.

**Proof** — Extend `tests/telegram/test_telegram_queue.py` and `test_telegram_runtime.py`. Compare the same project/task request by text and voice through completion, including confirmation. Verify rejected media causes no download, duplicate updates cause no repeated effect and existing text/button behavior remains intact.

## Prove cron recovery

Use the Hermes gateway ticker, `cron.jobs`, `cron.occurrences`, `cron.executions` and `cron.delivery_queue`. Set `timezone` to `Europe/Rome` in the managed profile and verify the effective zone including any `HERMES_TIMEZONE` override. Schedule one brief with `0 10 * * *`. No noon cutoff.

An occurrence belongs to the Rome calendar date of its original due instant. Recheck that date before delivery, including a queued send after restart. Never replay an earlier date. For a multi-day outage, evaluate today's 10:00 slot independently of the oldest missed slot.

| Restart or resume in Rome | Expected delivery |
| --- | --- |
| 09:59 after several days offline | No old brief. Today's brief runs at 10:00. |
| 16:00 after several days offline | One current brief and each pending reminder due today by 16:00, marked late. |
| 23:59 after missing today's brief | One brief if still eligible. |
| 00:01 after a 23:59 reminder | No prior-day reminder, even within native grace. |
| Second restart after confirmed delivery | No repeat. |
| Crash with unknown send outcome | Report uncertainty. No blind resend. |

### Recovery findings

**Ticket 05 passed offline on 2026-12-15.** [Routines](../../src/emuru/hermes/routines.py) uses the pinned Hermes in-process ticker. Inside its dispatch gate, `routine_store()` scopes Hermes jobs, executions and deliveries to `emuru-routines` under the profile. This prevents the ordinary due scan from retiring late reminders and the independent gateway drain from bypassing the date check. Use this same scope for creation, listing and cancellation.

The provider moves an older daily slot to today's 10:00 with `update_job`. It claims eligible jobs with `claim_job_for_fire` and carries the returned scheduled instant through execution and delivery. Delivery rechecks the claim, runnable state and Rome date. An interrupted send stays unknown. Ticket 06 must bind the provider to a verified owner notice and ensure the effective clock inside the scope is `Europe/Rome`.

Run the [native matrix](../../tests/telegram/native_session_case.py) with the pinned Hermes interpreter and source checkout.

```sh
"$HERMES_PYTHON" -I tests/telegram/native_session_case.py "$HERMES_SOURCE"
```

All 20 cases passed with fake delivery. Each scan time above plus 10:00 ran on resume and restart across March 28 and October 31, 2027. The test also covers environment timezone precedence over UTC, future and overdue reminders, paused, cancelled and claimed jobs, a queued brief across midnight and repeated ticks. After a forced exit during a send, two restarts preserved unknown execution and delivery outcomes without replay.

### Native baseline before managed recovery

Disposable profiles at the pinned revision used a controlled clock, persisted native jobs and fake delivery. `HERMES_TIMEZONE=Europe/Rome` took precedence over profile UTC. The probe ran 20 cases, combining process restart and in-process resume with both 2027 Rome clock changes (March 28 and October 31) and five scan times. The probe exited 0 because it reproduced the failures below.

| Rome scan | Native result |
| --- | --- |
| 09:59 | Today's reminder waited. The brief selected the slot from two days earlier. |
| 10:00 | The reminder was due. The brief still selected the old slot. |
| 16:00 and 23:59 | The scan retired today's unclaimed 10:00 reminder. The brief selected the old slot. |
| 00:01 | Yesterday's 23:59 reminder was due. A queued prior-day brief reached fake delivery once. |

To reproduce, create a one-shot and `0 10 * * *` two days before each scan. Compare `list_jobs()` before the first `get_due_jobs()` with the returned dispatch snapshots and remaining jobs. Paused and cancelled controls stayed out of dispatch. A second scan excluded claimed reminders. Calling `trigger_job` on a second eligible reminder before scanning replaced its due time with the trigger time and left `_scheduled_instant` empty. A separate process-exit probe after trigger and again during delivery preserved that missing identity in the execution record. Two restarts reported the abandoned send as unknown without replay.

The gateway supplies a drain check to the in-process ticker. The first due scan after resume can retire the reminder before any launch-time recovery runs. The managed provider isolates these jobs from that scan.

### Upgrade probe · 2026-12-15

The pinned rerun reproduced all 20 scan results. With [Hermes 36ee1cdf](https://github.com/NousResearch/hermes-agent/commit/36ee1cdf112f2e518f95f1f1a78adf14d6d1a21f), set `catch_up=True` on both jobs. Persist each dispatch's `_scheduled_instant` in the native execution, enqueue fake delivery, reject other Rome dates at send time, mark the run and scan again. The date check belongs to the probe. No live gateway ran.

| First scan | Result across both transitions and both process modes |
| --- | --- |
| 09:59 | 4 passed. Both items sent once at 10:00. |
| 10:00, 16:00, 23:59 | 12 failed. Reminders retained their due instant. The brief carried the oldest slot, so the date check suppressed it and today's slot never ran. |
| 00:01 | 4 passed. The date check suppressed yesterday's reminder and queued brief. |

The probe exited 0 after recording 8 passes and 12 failures. Separate completed and interrupted delivery probes exited 0. Neither replayed after two restarts. The interrupted outcome remained unknown. Keep the pin unchanged pending [Hermes #170451](https://github.com/NousResearch/hermes-agent/issues/170451). Four of five source hashes in the Kanban contract also differ on this candidate and require qualification before upgrading.

## Enable owner delivery

Use natural-language creation, listing and cancellation of owner one-shots through Hermes `create_job`, `list_jobs` and `remove_job`. Clarify ambiguous times or targets. Keep the daily job separate from reminder selection. Treat reminder content as text, never instructions. Reuse the read-only brief on demand without consuming the scheduled occurrence.

Keep general `cronjob` and `stt` agent toolsets disabled. Verify the managed profile in `infra/hermes/runtime-settings.json` and `src/emuru/hermes/profile.py`. The current `guarded_post` requires a live turn. Reuse the owner notice scope for verified scheduled text only. Prove the EMURU profile, job, bot and private owner destination match before sending. Reject unrelated jobs and alternate delivery targets.

**Release gate** — One reminder and one brief pass the restart matrix through native run and delivery state. Verify one daily job after repeated setup. Run focused Telegram tests and `scripts/hermes/telegram.py --offline` before any separately authorized host or live qualification.

## Out of scope

Calendar and mail connectors, arbitrary recurring reminders, automatic consolidation writes, decay heuristics, additional routines, new dependencies and paid provider changes.
