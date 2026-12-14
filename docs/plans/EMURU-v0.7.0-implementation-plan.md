# EMURU v0.7.0 implementation plan

**In progress.** Ticket 01 added read-only planning with [offline coverage](../../tests/telegram/test_daily_planning.py).
Ticket 02 passed [native host qualification](../releases/v0.7.0-local-stt.md).
Voice admission, voice project requests, cron recovery, delivery, reminders,
scheduled briefs and release acceptance remain open. See the [handoff](../HANDOFF.md).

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

**Compatibility gate** — Pinned Hermes `7157422022ff06f3e632d1dd394ee1253b17ad37` retires unclaimed one-shots over 120 seconds late in `cron/jobs.py`. Recurring `cron.catch_up_missed` does not enforce calendar dates. Configuration alone is insufficient.

First test whether supported job operations can recover an eligible reminder before Hermes retires it. Evaluate `list_jobs` and `trigger_job` before the first due scan using the existing gateway launch path. Preserve original due time and exclude cancelled, paused, claimed, completed and uncertain runs. A manual trigger changes `next_run_at` and lacks a scheduled occurrence key. Prove deduplication, including a crash during recovery. Check resume without process restart as well.

Use an isolated Hermes profile, controlled clock and fake delivery. Exercise the table for both job types, both Rome daylight-saving transitions, cancellation and pending delivery across midnight. If no supported path passes, block unattended rollout and report the exact unsupported case. Do not patch Hermes internals, edit its store directly or add a scheduler.

## Enable owner delivery

Use natural-language creation, listing and cancellation of owner one-shots through Hermes `create_job`, `list_jobs` and `remove_job`. Clarify ambiguous times or targets. Keep the daily job separate from reminder selection. Treat reminder content as text, never instructions. Reuse the read-only brief on demand without consuming the scheduled occurrence.

Keep general `cronjob` and `stt` agent toolsets disabled. Verify the managed profile in `infra/hermes/runtime-settings.json` and `src/emuru/hermes/profile.py`. The current `guarded_post` requires a live turn. Reuse the owner notice scope for verified scheduled text only. Prove the EMURU profile, job, bot and private owner destination match before sending. Reject unrelated jobs and alternate delivery targets.

**Release gate** — One reminder and one brief pass the restart matrix through native run and delivery state. Verify one daily job after repeated setup. Run focused Telegram tests and `scripts/hermes/telegram.py --offline` before any separately authorized host or live qualification.

## Out of scope

Calendar and mail connectors, arbitrary recurring reminders, automatic consolidation writes, decay heuristics, additional routines, new dependencies and paid provider changes.
