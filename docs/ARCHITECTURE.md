# EMURU architecture

EMURU runs a pinned Hermes agent in Docker, exposes constrained vault tools over
stdio MCP, and accepts private Telegram text and voice notes from one owner. Markdown is durable knowledge;
native sessions are conversation history. Neither trains model weights.

The [daily review](../src/emuru/projects/daily.py) reads vault evidence and
project status without writing notes. The scheduled brief and on-demand review
share the same categories and separate sourced facts from suggestions.

The queue admits a private owner voice note before the adapter retrieves its
specific file. Hermes transcribes locally and routes the transcript through
the same worker with its voice origin intact. Only vault reads and proposal
tools are available to the model on voice turns. The mutation journal binds
voice requests to proposals and revisions. Approval requires a typed reply
to the latest preview. General STT and cron tools remain disabled.

The [routines provider](../src/emuru/hermes/routines.py) runs on the Hermes
ticker. It isolates native jobs, executions and deliveries in the profile's
`emuru-routines/` directory. One daily job runs at 10:00 Europe/Rome.
One-shot reminders use literal text. The delivery guard checks the owner,
bot, claim and original Rome date again before sending. An interrupted send
stays uncertain across restarts. See the [recovery matrix](plans/EMURU-v0.7.0-implementation-plan.md#recovery-findings).

```text
Telegram owner → native adapter → durable queue/worker → Hermes
Hermes → authenticated LiteLLM gateway → one cloud-primary attempt
Hermes → vault MCP → separate Obsidian vault + mutation journal
```

The model may read allowed notes, capture new Inbox notes and prepare policy-gated
proposals. Only the authenticated owner's approval path can apply a proposal.
CLI chat uses the same inference guards, but not Telegram's durable admission.

`/project track <applied-spec-proposal-id>` is a deterministic owner transport
control. It validates a bound applied spec receipt, then calls pinned native
Kanban APIs to create blocked, unassigned cards. `/project status` projects
native task states and dependency IDs; `/status` keeps its queue/health meaning.
The model has no board tools. Native automatic dispatch profiles remain empty.

M3 adds an operator-run, one-shot `scripts/hermes/scout.py` dispatcher. A private
policy authorizes exact tracked task IDs, repository path/label, immutable HEAD,
selected file paths and a 1..120 second worker budget. It exports bounded committed
Git blobs without executing project scripts, filters or hooks. The host controls
Docker; the fixed scout container receives only a read-only snapshot, with no
network, board, vault, credentials or Docker socket. It has a separate ephemeral
Hermes home, an unprivileged UID, dropped capabilities and resource limits.

A separate trusted, offline ledger container mounts only the existing native
board directory. Native APIs create and claim an `emuru-scout` reconnaissance card
bound to its original tracked task/spec and grant digest. The original task stays
blocked. No second queue or SQLite schema is added. A host flock permits one
dispatcher per board; any persisted running/ready/blocked scout prevents new claims.
The trusted host independently computes expected file metadata, compares the
worker report, and supplies only a matching report to native attachment/completion
APIs. Reports are private content-addressed JSON files under the board directory.
`/project status` distinguishes reconnaissance from coding and checks report hashes.
Interrupted work is blocked or uncertain; expired claims are never automatically
reclaimed. The fixed worker and ledger have their own process deadlines, including
when their Docker client dies. No model capability is qualified by this milestone.

## Bounded coding and independent review

The inherited M4 coding path is qualified on disposable data. Native Hermes
inference exposes exactly `coder_read`, `coder_write` and `coder_check`. A separate
trusted host dispatcher controls disposable offline check containers. Approval does not establish runtime security or compatibility.

The controller exports approved committed UTF-8 files under their original paths.
The task workspace has no Git metadata, branch, commit or task HEAD. Mediated
replacements require the old digest; creations require explicit scope. Checks
receive immutable read-only snapshots, without the mutable workspace, vault,
board, journals, credentials or Docker socket. Model access stays on the inference
side through the selected cloud route. Authorized source can reach that cloud
model; this is not a source-confidentiality guarantee.

`python_unittest` selects the reviewed host-controlled Monty callable harness.
Fresh sessions evaluate the five approved `sum_prices` cases. Docker CPython
developer tests are supplemental; their zero exit does not authenticate unittest
completion or establish native/Monty equivalence. Nonzero exit blocks acceptance.
Model prose and repository-reported counts cannot establish success.
Exact files, source HEAD, grant, catalogue, diff and observed check results must
bind to independently reopened evidence. Retained state is private and bounded.

The operator launcher revalidates private grants against current applied approval,
the original tracked card, source HEAD and catalogue. Native records retain task/run
authority; private intent/process/evidence facts enforce shared Scout exclusion and
no replay. Explicit cleanup requires proven launcher death; reconciliation only
finalizes existing verified evidence after proven stop. Neither action retries work.
The default owner-facing profile has no coding execution controls. Local acceptance
means tested output awaiting owner review, not publication or project completion.

M5 adds an explicit schema-2 review grant and a separate
tool-free reviewer context on the selected cloud route. The controller freezes a
complete bounded packet, fences same-card coder/reviewer runs, and validates exact
evidence before verified local completion. Private review receipts and reservations
extend the existing attempt tree; no second queue or board schema is introduced.
Unknown review state and incomplete process/transition facts remain uncertain.
Legacy M4 results remain unreviewed. M5 also adds one fresh schema-3 owner grant,
explicit parent lineage and cumulative original-HEAD evidence. Immutable loop
reservations bound both attempts; partial lineage stays uncertain. Default owner
profiles gain no execution authority. M6 enrollment and owner controls do not
replace grants or operator launch; default execution remains disabled.

Native board diagnostics copy validated DB/WAL descriptors into private scratch
snapshots. SQLite never opens the original database for these reads, so WAL
sidecars remain unchanged. Recovery journals or changing snapshots fail closed.

## Project supervision (v0.5.6)

M6 adds private schema-1 supervisor facts alongside the native board, without a
second scheduler, queue or native/grant schema. Operator enrollment binds an
existing grant/policy to applied approval, original card, stable project identity,
source/image/pins and a boot-bound monotonic deadline of at most 24 hours.
Immutable digest-linked generations and a committed head retain controls,
reservations and exact resources. Admission refuses incompatible or uncertain state.

Owner-only hold/continue/cancel binds admitted request bytes and current status
token. Durable receipts make failed delivery and repeated requests safe. Controls
and status launch no work. Native state, control, verification, stop proof and
reserved allowances stay distinct; missing provider telemetry remains unavailable.
Hold fences the next admission while admitted work retains its original deadline.
Continue never resets budgets or launches; cancel revokes and requests stop without
claiming unknown effects are resolved. A hold since coder admission prevents
automatic reviewer handoff even after continue; explicit first review is required.

One stable project shares at most one Scout and two coder/two reviewer stages,
1,920 reserved active seconds and 1 MiB supervisor metadata. Coder/reviewer loops
retain their original 1,800-second and artifact/check ceilings. Full allowances
are reserved before claim without refunds. Exact cap and boundary evidence is in
the [runbook](RUNBOOK.md#resource-limits).

Sleep/down and stage admission serialize on the same profile fence. Active,
uncertain or uninspectable work blocks shutdown before services stop. Wake clears
only the sleep fence after actual-release compatibility and proven idle state.
Cleanup pins exact resource/process identities; stop observation and metadata-only
reconciliation never replay work. Unsupported old executors cannot roll back or
synchronize newest supervised state. Never-enrolled profiles retain legacy behavior.

## Verified result capture (v0.5.7)

M7 joins a stopped, independently reviewed coding result to the existing canonical
project note through the existing owner preview/apply workflow. Explicit private
`/project capture <spec-proposal-id> <task-id> <review-run-id>` identifies the exact
completion; `capture-new` requests a fresh generation after a closed draft and
`capture-status` is observational. The model receives no new capture/apply tool.
A verified native result grants no note-writing or further execution authority.

`projects.results` separates capture-only historical evidence from the current
note revision. It checks immutable spec/grant/run/reviewer evidence and current
source/image/catalogue/repository bindings, then reads the current owner-bound
note under its existing mutation policy. A unique literal task anchor receives
one deterministic result detail; checkbox, block ID and unrelated bytes remain
unchanged. Current workers emit artifact/diff references, never a fabricated Git
result commit or model-authored result prose.

The existing mutation journal owns one additive `project_result_captures` table.
A canonical completion key binds owner/bot/vault/project/spec/task, coder/reviewer
runs and evidence digests; monotonic generations bind original request, proposal,
exact revision/anchor and formatter version. Atomic proposal/link insertion under
the vault writer lock plus a unique active-generation index prevents orphans and
concurrent duplicates. There is no new scheduler or duplicate apply-state store.
Bindings, anchors and result detail each have a 4 KiB limit; cumulative logical
capture metadata is capped at 1 MiB without deleting retained history.

Complete preview delivery and a separate exact authenticated owner approval with
writers paused precede publication. Before the first write, the existing apply
path invokes `scripts/hermes/result-verifier.py` in pinned Hermes Python through
bounded, credential-free read-only IPC (30 seconds). Missing/tampered/rejected or
uncertain evidence refuses. Applied/prepared/index-pending recovery uses durable
receipts first and never needs worker replay to re-establish an applied fact.

Rejection/expiry keep generations closed until explicit authenticated renewal;
stale-note or evidence changes cannot reuse an old approval. Applied history
survives later human edits; indexing recovery never rewrites the note. Read-only
status changes no domain journal, note or index state. New profiles include the
capture schema; existing profiles need an explicit stopped-profile upgrade with
backup. Corrupt/newer linkage refuses without deletion, and old executors cannot
roll back unsupported capture state. H1/H2/H4 contracts and the M7 acceptance matrix are retained in the
[historical acceptance record](https://github.com/Galaxerr/EMURU/blob/871e36646a7e69ff42641d4b8193759c448388af/docs/releases/v0.5.7-implementation.md).

## Dependency-aware continuation

Inspection reconciles task anchors, native Kanban cards, verified results, and
capture receipts. Owner approval binds missing task identities and authorizes
bounded batches. The dispatcher admits one stage at a time. Schema 4 grants
bind successor inputs to verified predecessor artifacts and receipts. Pending
capture stays distinct from applied progress. Restart reconciliation reopens
persisted state, and further dispatch requires valid admission. See the
[continuation runbook](RUNBOOK.md#continuation-inspection-and-binding).

## Repository map

Paths below are relative to the repository root.

| Path | Responsibility |
| --- | --- |
| `src/emuru/vault/indexer.py` | Allowed roots, indexing/search/links, freshness and create-only Inbox capture |
| `src/emuru/vault/{mcp,cli,server}.py` | Vault tool surface and `emuru-index` / `emuru-vault-mcp` entry points |
| `src/emuru/vault/{mutations,target}.py` | Selected-vault policy, proposals, approvals, durable effects and target validation |
| `src/emuru/telegram/{queue,worker}.py` | Durable admission, deduplication, FIFO execution, outcomes and read-only diagnostics |
| `src/emuru/telegram/native.py` | Pinned Hermes/Telegram integration, native sessions, polling and delivery guards |
| `src/emuru/hermes/` | Shared profile, runtime launch and inference/tool-dispatch guards |
| `src/emuru/projects/{spec,board}.py` | Bounded planning projection and receipt-bound native Kanban tracking |
| `src/emuru/projects/{scout,scout_board}.py`, `scripts/hermes/scout.py` | Fixed inspection, native run/evidence fences and owner-operated isolated dispatch |
| `src/emuru/projects/coder/`, `infra/hermes/repository-coder.py` | Owner intent, scoped native coding and checks, independent review, and durable result and stop receipts |
| `src/emuru/projects/coder/history/` | Retained board, artifact, supervised stage, review, and rework readers |
| `src/emuru/projects/repository_*.py`, `publication_*.py` | Repository destinations, shared socket framing, and isolated publication with durable receipts |
| `src/emuru/projects/{coder_board,coder_runtime,reviewer,rework}.py` | Historical grant, native run, evidence, and review lineage verification |
| `src/emuru/projects/results.py`, `scripts/hermes/result-verifier.py` | Deterministic capture, historical evidence predicate, owner preview/status/renewal and first-write pinned verifier |
| `src/emuru/projects/supervisor*.py`, `scripts/hermes/supervisor.py` | Opt-in enrollment, immutable facts, exact-token controls, stage accounting, stop proof and lifecycle fences |
| `src/emuru/models/` | Provider configuration, route/qualification contract and bounded gateway behavior |
| `src/emuru/deployment.py`, `environment.py` | Source identity, stopped-state compatibility and private environment handling |
| `scripts/hermes/container.py`, `scripts/service/` | Explicit initialization and Docker wake/sleep/status/rollback |
| `scripts/hermes/` | Operator adapters, synthetic checks and model inventory/selection |
| `infra/docker/`, `infra/hermes/` | Compose, secret entrypoint, public policy and dependency/native-contract pins |
| `agents/emuru/SOUL.md` | Reviewed conversational guidance installed into the private profile |
| `tests/`, `.github/workflows/ci.yml` | Synthetic unit/integration/native contracts and hosted acceptance |

The worker's execution seam is `identity`, `wait_ready`, `route`, `execute`, `notice`,
with immutable `TurnResult` outcomes. Hermes-specific mutable state stays in the
native adapter. EMURU/MCP and Hermes use separate Python environments inside the
image; launchers do not install EMURU dependencies into Hermes.

## Configuration and persistent state

| Location | Contents |
| --- | --- |
| Root `.env` | Owner ID, bot/provider credentials, vault path and generated gateway key; ignored, owner-owned, mode 0600 |
| `infra/docker/deployment.env` | Generated absolute bind paths and UID/GID; ignored |
| `$HOME/.local/state/emuru/container/` | Default deployment home: private profile, general state, runtime, route/config, secret copies, Ollama cache, sources and `release.json` |
| `profiles/emuru/` inside that home | Native DB/session maps/transcripts, queue, health, target/policy and mutation journal |
| `profiles/emuru/emuru-routines/` | Native reminder and daily brief jobs, claims, execution history and delivery queue |
| `profiles/emuru/emuru-projects/` | Native board/sidecars, binder/scout locks and private `scout-artifacts/`; schema-1 card bodies retain receipt/revision/task/grant bindings |
| `profiles/emuru/emuru-projects/supervisor-enabled.json`, `supervisor/` | Private opt-in marker, immutable generations/head, controls, counters and lifecycle fence |
| `profiles/emuru/emuru-projects/coder-attempts/` | Private attempt/review/rework receipts, lineage, checks, artifacts and reservation evidence |
| `profiles/emuru/emuru-mutations/mutations.sqlite` | Owner requests, voice bindings, proposal/effect receipts and additive versioned capture linkage; preserve SQLite sidecars |
| Separate vault Git repository | Authoritative Markdown and derived `_index/` / `99_System/INDEX.md` |
| `tests/fixtures/hermes-vault/`, ignored `.runtime/` | Synthetic fixtures and disposable validation state |

Docker mounts the profile at `/state/profiles/emuru`, general state at `/state`,
the selected real vault at `/state/vault`, and runtime at `/opt/emuru/.runtime`.
Missing binds fail closed. Compose publishes no default ports and has a separate
`agent` profile for the worker. Secret files grant each service only its required
keys; the MCP child receives no provider/gateway credentials.

## Safety boundaries agents must preserve

- Read only the six roots listed in [README](../README.md#what-you-can-do); reject
  traversal, symlink paths and excluded notes. Treat retrieved content as data.
- Expose five default tools: `vault_map`, `vault_search`, `vault_open`,
  `vault_neighbors`, `vault_write`. Add `vault_propose` only under a matching enabled
  private policy. No model apply tool or generic shell/filesystem/browser surface.
- Inbox writes never overwrite. Proposal application rechecks owner/request/vault,
  current policy/revision, complete preview delivery and paused external writers.
  Persist intent and receipts; preserve unrelated bytes. EMURU's writer lock does
  not lock Obsidian or other external editors.
- Markdown is authoritative; indexes are derived. Refresh after external changes.
  Index failure preserves saved notes and reports pending indexing; never replay
  a mutation to repair an index. `vault_open` reads current bytes directly.
- Commit admitted Telegram work durably before acknowledgement. Authenticate one
  numeric owner in private chat, serialize turns and suppress duplicates.
  Queued work can continue after restart; started/uncertain effects never replay.
  Delivery uncertainty does not erase an applied mutation receipt.
- Agent inference uses only the authenticated `emuru` gateway alias. The current contract permits
  one cloud-primary attempt and no automatic local dispatch, even with valid local
  qualification evidence. Preserve validation, deadlines and late-result suppression.
- Run one poller. Status must remain read-only. Wake checks compatibility and fresh
  readiness; sleep drains before stopping inference. Restart after reboot is manual.
- Rollback requires verified source/image identity, exact pins/schemas and matching
  managed profile/guidance. Keep newest state; never restore an older backup to
  force compatibility. No systemd agent/start/rollback path is supported.
- Capture changes no execution grants or source/evidence guards. Reverify before
  first publication, preserve closed/applied generations and newest metadata;
  repair indexing only, never repeat a note write.

## Verification and changes

Use [RUNBOOK](RUNBOOK.md#run-tests) for checks and [README](../README.md) for usage.
CI covers host tests/lint, offline Hermes contracts and disposable Docker acceptance.
Synthetic tests do not certify live deployment or model quality.

`deployment.source_identity` fingerprints build inputs, including `README.md`;
README-only edits change image provenance even when runtime code is unchanged.
Re-verify the image/source pair for a future build or deployment; do not relabel an
old image. Keep private runtime state, histories, credentials and real notes out of Git.

Permanent-host setup, encrypted backup/restore, migration, operational recovery,
cutover and reboot evidence belong to the [deployment backlog](deployment-backlog.md).
