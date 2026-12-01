# EMURU

EMURU is a self-hosted knowledge assistant for an Obsidian vault. Chat privately
with your Telegram bot to find notes, follow links, save Inbox notes, and review
proposed project or task changes. Conversation history persists across restarts.

**v0.6.1.** Ask the private Telegram bot to edit an enrolled repository under
standing authority. A restricted Hermes coder runs the enrolled checks and an
independent review verifies the result. Private GitHub repository creation and
working-branch publication require separate approval and an enabled publisher.

The [release acceptance record](docs/releases/v0.6.1-implementation.md#v061-release-acceptance)
lists the qualification evidence and candidate identities.
Verify the source fingerprint and matching image before deployment.

The runtime remains Docker-only and cloud-primary-only. Inference uses an
authenticated LiteLLM gateway with one cloud attempt and no automatic local
fallback. Permanent-host production certification is a separate milestone.

## What you can do

- Search and read notes, navigate backlinks, and request grounded daily reviews.
- Save new Markdown notes in `00_Inbox` without overwriting existing notes.
- With an explicitly enabled mutation policy, preview and approve a note creation
  or an exact update under approved roots. The model cannot apply proposals.
- Plan a new project or continue an existing project with scoped tasks and planned
  acceptance checks. Track an applied spec with `/project track <proposal-id>`;
  inspect native Kanban IDs/status with `/project status <proposal-id>`.
  Tracked tasks remain blocked and unassigned until separately authorized work.
- Run an opt-in, offline read-only scout against explicitly selected committed
  repository files. Reports retain baseline HEAD, file hashes and a native Kanban
  receipt. See [scout operation](docs/RUNBOOK.md#read-only-repository-scout-v053).
- Qualify one separately authorized coding task with a private immutable grant,
  selected-file workspace and authenticated status. See the
  [coder runbook](docs/RUNBOOK.md#bounded-operator-run-coding).
  Capture verified, independently reviewed output through the separate flow below.
- With explicit review authority, require independent review before verified local
  completion. Findings can request changes or block unsafe work. Authorize at most
  one rework on the same card; a second rejection is terminal. Repeated launches
  inspect existing facts, and uncertain work is never automatically replayed. See
  [review and rework operation](docs/RUNBOOK.md#disposable-integrated-coding-qualification).
- Inspect enrolled work with `/project status`; use exact-token owner controls to
  hold, continue or cancel. Hold permits an admitted stage to drain; continue
  launches nothing; cancel preserves uncertainty until stop is proven. See
  [project supervision](docs/RUNBOOK.md#project-supervision-v056).
- Capture a verified result beside its existing task using `/project capture`;
  approve exact note bytes separately. Rejection, stale edits, expiry, restart and
  indexing failure preserve the note/evidence without duplicate publication. See
  [verified result capture](docs/RUNBOOK.md#verified-result-capture-v057).
- Inspect and bind existing tasks, then approve a bounded continuation batch.
  See [continuation operation](docs/RUNBOOK.md#continuation-inspection-and-binding).
- Start a fresh conversation with `/new`; previous transcripts remain preserved.

Readable roots are `00_Inbox`, `10_Projects`, `20_Areas`, `30_Resources`,
`40_Journal`, and `90_Archive`. `99_Private`, other roots and symlink paths are
excluded. Allowed note content can reach your selected cloud provider.

## Get started

Requirements: Linux, Python 3.12+, uv, Docker Engine with Compose v2+, a Telegram
bot token, your numeric Telegram user ID, and access to a tool-capable cloud model.
The Docker image includes the pinned Hermes runtime. Keep your real vault in a
separate Git repository with a `00_Inbox` directory.

From the repository root:

```bash
uv sync --locked
if [ ! -e .env ]; then install -m 600 .env.example .env; fi
chmod 600 .env
${EDITOR:-nano} .env
```

Set `TELEGRAM_BOT_TOKEN`, `EMURU_TELEGRAM_OWNER_ID`, `EMURU_VAULT_PATH` (absolute
vault path), and the selected provider key in `.env`. Keep it owner-owned and out
of Git. Groq `openai/gpt-oss-120b` is the development candidate default; Ollama
Cloud, Gemini and OpenAI remain explicitly selectable. A configured local
candidate does not enable automatic local inference.

The v0.6.0 disposable qualification used six Groq Free-plan requests for one
synthetic coding task and independent review. Authenticated private Telegram
capture and exact application passed. See [live qualification](docs/releases/v0.6.1-implementation.md#live-qualification).

For a **new installation**, follow [container deployment](docs/RUNBOOK.md#container-deployment)
to select the route, initialize private state and install guidance. Existing
installations must follow [updates and rollback](docs/RUNBOOK.md#docker-updates-and-rollback).
Initialization writes state and builds images; do not use it to repair an existing installation.

Once initialized:

```bash
scripts/service/status.sh
scripts/service/wake.sh
scripts/service/sleep.sh
```

Wait for fresh `EMURU READY` before sending work. Only your configured Telegram
account, in a private text chat, can use the bot. Services do not restart
automatically after reboot; inspect status and wake explicitly.

## Approve changes

Review the complete proposal, then pause Obsidian, synchronization and other vault
writers before choosing Accept. Reject or reply with edits to change the proposal.
For verified-result capture, use the exact preview approval instruction; a fresh
`capture-new` flow replaces generic revision. Commands for ordinary proposals are
available when replying or using buttons is inconvenient:

```text
/apply <proposal-id> writers-paused
/cancel <proposal-id>
/revise <proposal-id> <requested edits>
/propose-new <request>
```

Repeated mutation text reuses its existing proposal or outcome. Untouched drafts
expire after 24 hours. See [proposal operation](docs/RUNBOOK.md#owner-approved-proposals)
for activation and recovery. If an outcome is uncertain, inspect the note and
receipt before resubmitting; completed or uncertain work is never replayed.

## Development

Tests use synthetic inputs and need no provider credentials:

```bash
uv run --frozen pytest tests
uv run --frozen ruff check .
uv run --frozen ruff format --check .
```

[Docker validation](docs/RUNBOOK.md#run-tests) additionally checks the pinned native
runtime, gateway, lifecycle and rollback without a live Telegram poller.

## Documentation

- [RUNBOOK](docs/RUNBOOK.md): setup, daily operation and troubleshooting.
- [ARCHITECTURE](docs/ARCHITECTURE.md): repository map, state and safety boundaries.
- [v0.6.1 release acceptance](docs/releases/v0.6.1-implementation.md#v061-release-acceptance):
  repository lifecycle, guarded intake, and release packaging.
- [v0.6.0 release acceptance](docs/releases/v0.6.1-implementation.md#v060-acceptance-record): technical
  and live qualification, owner acceptance and release gates.
- [Milestone roadmap](docs/plans/EMURU-v0.6.0-implementation-plan.md): M1–M9 design and acceptance criteria.
- [Deployment backlog](docs/deployment-backlog.md): future permanent-host setup and recovery tooling.
