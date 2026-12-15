2026-12-15 19:11 UTC

# EMURU session handoff

This snapshot was accurate when written. Recheck the branch, working tree,
remote, CI, pull requests and issue status before acting.

## Resume here

Start with `git status -sb` and `git log -6 --oneline`. The branch was
`feat/v0.7.0-routines-and-voice-input`. Read [AGENTS.md](../AGENTS.md) and
the [v0.7.0 plan](plans/EMURU-v0.7.0-implementation-plan.md). The detailed
spec and tickets live locally under `.scratch/emuru-v0.7.0/`. If that directory
is missing, recover the original ticket before implementing it.

| Work | Where to verify |
| --- | --- |
| 01 · On-demand planning | `d5c2c4a`, CI fix `ba69851`, [offline tests](../tests/telegram/test_daily_planning.py) |
| 02 · Local transcription | `e0b0be9`, [host qualification](releases/v0.7.0-local-stt.md) |
| 03 · Private owner voice | `eebb068`, egress diagnostic fix `e6fe9b0` |
| 04 · Voice project proposals | `1ea712c`, [runtime tests](../tests/telegram/test_telegram_runtime.py) |
| 05 · Cron recovery passed offline | [controlled results](plans/EMURU-v0.7.0-implementation-plan.md#recovery-findings) |
| 06 · Guarded owner delivery passed offline | [Native one-shots](../tests/telegram/native_session_case.py), `scripts/hermes/telegram.sh --runtime-check` |
| 07 · Conversational reminders passed offline | `e5afa65`, [Native Telegram and restart cases](../tests/telegram/native_session_case.py) |
| 08 · Daily brief passed offline | `e62d3f3`, message length fix `df31283`, [native delivery](../tests/telegram/native_session_case.py) |

## 09 · Release decision — NO-GO

Live qualification requires separate authorization. No live profile changed.
Verify a private owner voice request with local `faster-whisper`, no cloud
fallback, equivalent text behavior, typed approval and one project or task
effect. Check owner and approval restrictions. Verify reminder creation,
listing, cancellation and delivery. Observe one 10:00 Europe/Rome brief
with all four categories, cited **Stored facts** and separate **Suggestions**.

### Controlled results

On Hermes `7157422`, two scheduler starts retained one `0 10 * * *` job.
Fake Telegram received one late brief with fresh tasks, commitments, next
actions and blockers after a note changed. The note stayed unchanged.
Scheduled suggestions use local guidance. Long briefs omit whole entries
to fit one message. On-demand planning remains independent.

Try “Remind me tomorrow at 16:00 to call Sam”, “List my reminders” and
“Cancel reminder ID” using the listed ID. Times use Europe/Rome. Voice
changes require typing the exact request shown. Both DST transitions and
cancellation across restarts passed the 20-case recovery matrix.

Voice intake and revision-bound typed approval passed offline tests with fake
Telegram and transcription. Two process restarts after each of a completed and
an abandoned fake delivery produced no duplicate sends. The abandoned send
remained unknown. The restart and resume matrix checked the delivery guard for
both routines across both 2027 Rome clock changes. At 09:59 the brief
waited for 10:00. At 16:00 and 23:59 it ran once, marked late. At 00:01
the prior reminder and queued brief were suppressed. Cancellation and
confirmed sends survived restart without replay.

Offline verification on 2026-12-15 used the managed Hermes interpreter
and pinned checkout for the [matrix](plans/EMURU-v0.7.0-implementation-plan.md#recovery-findings).
All commands exited 0 with no failing assertions.

| Command | Result |
| --- | --- |
| `uv run --frozen pytest -q` | 1,372 passed, 10 skipped, 120 subtests passed |
| `uv run --frozen ruff check .` | Passed |
| `uv run --frozen ruff format --check .` | 213 files formatted correctly |
| `uv run --frozen python scripts/hermes/telegram.py --offline` | Queue and policy passed |
| `scripts/hermes/telegram.sh --runtime-check` | Native guards and fake Telegram passed |
| `"$HERMES_PYTHON" -I tests/telegram/native_session_case.py "$HERMES_SOURCE"` | 20 cases and interrupted delivery passed |

### Local CI at `b0e9a2e`

All eight jobs passed (exit 0). CI pytest reported 1,339 passed, 43 skipped
and 120 subtests passed. The native Telegram fixture now reads a task from
a note with YAML frontmatter. The Hermes container lacks PyYAML, so the
indexer uses the bundled Hermes parser there. Earlier runs also exposed
a missing `origin/master` base and five rejected comments. Keep the checkout
unchanged between image build and verification to preserve the source hash.

## Verification and operational limits

- The last host run used Hermes' managed environment. Check the interpreter
  selected by Hermes if imports fail. EMURU's uv environment is separate.
- Ticket 02 permission covered that installation and disposable qualification.
  Obtain separate authorization for further installs, live checks or paid calls.
- Use focused pytest cases and the [runbook](RUNBOOK.md#run-tests). For CI
  reproduction, use the repository workflow with
  `act push -P ubuntu-latest=catthehacker/ubuntu:act-latest --pull=false
  --action-offline-mode --concurrent-jobs 1 --env-file /dev/null --secret-file /dev/null --artifact-server-port 34568`
  when the runner image and actions are cached. Check lint and formatting before
  pushing. Stage only the requested work and commit follow-up fixes separately.
- README edits affect image provenance. Verify the source and image pair
  before deploying. No live Telegram rollout was performed.

## Suggested skills

Use the Skill tool to load `ultracave` and `ponytail:ponytail` for concise,
scoped work. For a selected ticket, use `mattpocock-skills:implement` if
available, or `mattpocock-skills:tdd` for focused regression tests.
Use `live-qualification` only for an authorized qualification window.
