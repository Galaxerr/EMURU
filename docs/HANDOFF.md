2026-12-14 18:25 UTC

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

The next voice ticket is `issues/03-voice-admission.md` under the local spec
directory. It has not started. Wait for the owner's ticket selection and
follow the planning rules in AGENTS.md. Read [ADR 0002](adr/0002-keep-native-hermes-within-the-owner-boundary.md)
and [ADR 0003](adr/0003-stage-telegram-input-before-native-dispatch.md) before
touching admission. Keep speech outside approval and control paths.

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
