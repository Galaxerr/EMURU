2026-12-15 13:24 UTC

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
| 05 · Cron recovery blocked | `28189a9`, [controlled results](plans/EMURU-v0.7.0-implementation-plan.md#recovery-findings) |

## 09 · Release decision — NO-GO

Keep 06–08 and unattended delivery blocked. Hermes candidate `36ee1cdf`
recovered late reminders but failed 12 of 20 controlled delivery cases.
Track [Hermes #170451](https://github.com/NousResearch/hermes-agent/issues/170451)
and repeat the matrix when today's brief retains its own scheduled instant.
The pin remains `7157422`.

Voice intake and revision-bound typed approval passed offline tests with fake
Telegram and transcription. Two process restarts after each of a completed and
an abandoned fake delivery produced no duplicate sends. The abandoned send
remained unknown. Live voice, reminders, scheduled briefs and the integrated
delivery matrix remain unverified. No live qualification was authorized.

Offline checks at `28189a9` on 2026-12-15 all exited 0.

| Command | Result |
| --- | --- |
| `uv run --frozen pytest -q` | 1,370 passed, 10 skipped, 120 subtests passed |
| `uv run --frozen ruff check .` | Passed |
| `uv run --frozen ruff format --check .` | 212 files formatted correctly |
| `uv run --frozen python scripts/hermes/telegram.py --offline` | Queue and policy passed |

## Verification and operational limits

- The last host run used Hermes' managed environment. Check the interpreter
  selected by Hermes if imports fail. EMURU's uv environment is separate.
- Ticket 02 permission covered that installation and disposable qualification.
  Obtain separate authorization for further installs, live checks or paid calls.
- Use focused pytest cases and the [runbook](RUNBOOK.md#run-tests). For CI
  reproduction, use the repository workflow with `act push --pull=false
  --action-offline-mode --concurrent-jobs 1 --env-file /dev/null --secret-file /dev/null`
  when the runner image and actions are cached. Check lint and formatting before
  pushing. Stage only the requested work and commit follow-up fixes separately.
- README edits affect image provenance. Verify the source and image pair
  before deploying. No live Telegram rollout was performed.

## Suggested skills

Use the Skill tool to load `ultracave` and `ponytail:ponytail` for concise,
scoped work. For a selected ticket, use `mattpocock-skills:implement` if
available, or `mattpocock-skills:tdd` for focused regression tests.
Use `live-qualification` only for an authorized qualification window.
