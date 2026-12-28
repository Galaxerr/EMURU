# EMURU operating runbook

Run commands from the repository root. Docker is the only supported application
runtime; host scripts are operator tools. For capabilities and credentials, start
with [README](../README.md). Permanent-host certification is tracked separately in
[the deployment backlog](deployment-backlog.md).

**[v0.7.0 implementation](releases/v0.7.0-implementation.md)** is complete. Repository execution and publication remain
opt-in. Verify the matching source and image before deploying this checkout.

## Review the day

Send “What should I prioritize today?” as private Telegram text. Check the
references under **Stored facts** before acting on **Suggestions**. An
unavailable source leaves a gap in the review. Retry after restoring access.
The review does not change task state or schedule a message.

The gateway schedules one daily brief at 10:00 Europe/Rome. It reads fresh
evidence at execution time and fits complete entries into one message.
An on-demand review leaves the scheduled slot intact.

## Voice and reminders

Before starting the poller, verify the [managed settings](../infra/hermes/runtime-settings.json)
and [private voice policy](../infra/hermes/telegram-settings.json). Use the
managed profile installer for the `emuru_routines` provider. The effective
timezone, including any `HERMES_TIMEZONE` override, must be `Europe/Rome`.
Keep the general `cronjob` and `stt` agent toolsets disabled.

The Docker build installs the pinned Hermes `stt-whisper` extra. For offline
speech, provision the complete Whisper `base` cache for the runtime user,
including the model blobs referenced by the snapshot. Verify a known clip
with network access disabled before relying on voice. The image alone does
not supply the weights. With `stt.provider=local`, failed or empty transcription
prompts a retry. Type the request if the backend is unavailable. Audio stays
out of cloud transcription. The transcript and task context may go to Groq.

Send a fresh microphone recording in the owner's private chat. Forwarded
recordings, audio attachments and mixed media are unsupported. For a project
or task change, pause external writers, review the latest preview and type
“I accept” in direct reply. A spoken decision, button or standalone apply
command cannot approve a voice proposal.

| Private message | Expected behavior |
| --- | --- |
| Remind me tomorrow at 16:00 to call Sam | Schedule one literal reminder in Rome time. |
| List my reminders | Show upcoming reminders in time order without internal IDs or the daily brief. |
| Cancel my reminder to call Sam | Cancel a single match. If several match, type the dated choice the bot offers. |

Use today, tomorrow or `YYYY-MM-DD` and a future 24-hour time. Choose another
time if the clock change skips or repeats it. For voice creation or cancellation,
type the exact confirmation shown. Reminder text never runs as an instruction.

After downtime, expect late delivery only for items due today in Rome.
The gateway suppresses earlier dates even if already queued. Inspect uncertain
sends before rescheduling. Keep the profile's `emuru-routines/` store with
the rest of the stopped backup. Do not recreate the daily job manually.

[Disposable qualification](releases/v0.7.0-acceptance.md) observed a late
brief. The live on-time check remains deferred. The successful voice test
used a paced Groq gateway. Ordinary deployments do not include that pacing.

## GitHub App identity qualification

The read-only verifier is a host operator tool. Provision the key only for an
approved verification window. Keep it outside the checkout, vault, application
profile, launcher, and owner, inference, check and coder container mounts. The separate
`emuru-publish` account must have no login shell, Docker access, or membership
in any other service group. Never use the task-engine account for this purpose.

1. On the trusted host, create the dedicated account if absent. Install the
   verifier from the reviewed release artifact into a root-owned directory. Run
   these commands as the host administrator after confirming the account and
   directories are dedicated to this purpose.

   ```bash
   sudo useradd --system --user-group --no-create-home --home-dir /nonexistent \
     --shell /usr/sbin/nologin emuru-publish
   sudo install -d -o root -g root -m 0755 /etc/emuru /usr/local/libexec/emuru
   sudo install -d -o root -g emuru-publish -m 0750 /etc/emuru/github-app
   sudo install -o root -g root -m 0644 /absolute/path/to/reviewed/src/emuru/projects/github_app.py \
     /usr/local/libexec/emuru/github-app-check.py
   ```

   Before installing a key, check `getent passwd emuru-publish`,
   `id emuru-publish`, and `getent group emuru-publish`. Confirm the login shell
   is `/usr/sbin/nologin`, the only group is `emuru-publish`, and its explicit
   member list is empty. Confirm no other local account uses that primary GID.

2. Create a private download directory with `mktemp -d` from the local trusted
   host. In GitHub, open **Settings → Developer settings → GitHub Apps →
   the configured App → General**. Record the numeric **App ID**. Generate a
   private key and save it directly into the private directory using a browser
   session without synced downloads. Keep the file out of chat,
   environment variables, clipboard, shared storage, and logs. Use the actual
   downloaded path in these commands.

   ```bash
   chmod 0600 /absolute/private/download/path/emuru-bot.private-key.pem
   sudo install -o root -g emuru-publish -m 0440 -- \
     /absolute/private/download/path/emuru-bot.private-key.pem \
     /etc/emuru/github-app/private-key.pem
   rm -- /absolute/private/download/path/emuru-bot.private-key.pem
   ```

3. Replace `123456` with the numeric **App ID**. The verifier checks the separately
   pinned installation and bot user IDs. In the GitHub installation settings,
   confirm the selected repositories. Replace `REPO_NAME` with a selected
   repository's short name, repeating `--repository` for each repository authorized
   for this check. Omit the flag to verify only the App, installation, and bot.

   ```bash
   sudo -u emuru-publish -g emuru-publish -- \
     /usr/bin/env -i /usr/bin/python3 -I -B \
     /usr/local/libexec/emuru/github-app-check.py --app-id 123456 --repository REPO_NAME
   ```

   The verifier prints IDs and visibility for the named repositories. It checks
   installation membership with an App JWT, then uses a separate repository-scoped,
   metadata-only installation token to check scope and fetch repository metadata.
   It revokes each token before printing.
   Review the full installation selection in GitHub settings. This command
   verifies only the repositories named on the command line.

4. At the end of the verification window, revoke the temporary App key in
   GitHub and remove its host copy with
   `sudo rm -- /etc/emuru/github-app/private-key.pem`.

5. For rotation, pause credential use, put the replacement in the same directory
   with the same ownership and mode, then rename it atomically over
   `private-key.pem`. Run verification again before revoking the previous key
   in GitHub. On suspected compromise, suspend the installation and revoke the
   affected App key in GitHub immediately. Removing a key file does not revoke
   tokens already issued.

## Approved GitHub App publication

Publication is disabled by default. Local coding and review require neither a
GitHub installation nor its credentials. In an authorized deployment, set
`EMURU_REPOSITORY_PROVIDER` and `EMURU_REPOSITORY_SOCKET_DIR` to select the
restricted coder overlays. Set `EMURU_PUBLICATION_REPOSITORY` to select the
publisher overlay. Save these non-secret settings in the owner-owned mode-0600
`infra/docker/deployment.env` during provisioning. For existing deployments,
copy previously exported sidecar bindings into this file once, while stopped.
Wake, sleep, status and rollback read the saved selection. Keep keys and
tokens in their dedicated credential stores.
Configure one enrolled local repository identifier, short GitHub repository
name and numeric repository ID with `EMURU_PUBLICATION_REPOSITORY`,
`EMURU_PUBLICATION_GITHUB_REPOSITORY` and
`EMURU_PUBLICATION_GITHUB_REPOSITORY_ID`. The App, selected installation,
account and bot identities are pinned by the publisher. The owner creates any
new remote manually unless conversational creation is enabled.

Set `EMURU_REPOSITORY_CREATION=1` for conversational creation. The pinned
personal App installation needs Repository creation (write) in addition to
Contents and Metadata. The publisher requests a separate creation token
without Contents access and revokes it after use. In the private owner chat,
ask «Create a repository called Lantern» and check the owner, name, visibility
and README initialization before accepting. Use the Accept button, `/accept`,
or an explicit reply such as «I approve».

An explicit request such as «Create a project note for Lantern» can also start
the flow. Once the new note is saved, accepting its repository offer opens a
separate creation preview. Declining either prompt leaves the note saved.

If the new repository requires selection, select it in the App's GitHub
installation settings and check `/project repository-created Lantern`. The
publisher verifies access against the numeric repository ID from the creation
response. Local coding enrollment and publisher configuration still require
their own authorization. If creation is unconfirmed, preserve the publisher
database. A same-name repository alone cannot establish who created it.

Prepare three dedicated host directories outside the source, vault and owner
mounts. Configure `EMURU_PUBLICATION_SOCKET_DIR` with owner UID 20002, the
owner application's primary GID, and mode `0750`. Configure
`EMURU_PUBLICATION_STATE_DIR` with UID/GID 20002 and mode `0700`. Configure
`EMURU_PUBLICATION_KEY_PARENT` with UID/GID 0 and mode `0755`. Inside it,
`github-app/` must have UID 0, GID 20002 and mode `0750`; its
`private-key.pem` must have UID 0, GID 20002 and mode `0440`. Reserve
UID/GID 20002 for the publisher. The owner application mounts only the socket
directory read-only. Preserve the private publication state across restart.

1. From the private owner chat, describe the edit and name its working branch,
   for example «Improve the README in Lantern on branch docs/readme». After
   independent review, check the diff, repository ID, working branch and
   expected head. Accept only after verifying privileged CI cannot run. Use
   the button, `/accept`, or a clear affirmative message. For a completed
   attempt, `/project publish-push <attempt> <branch>` opens the same preview.
2. The publisher rejects `main` and the current GitHub default branch. It
   checks GitHub metadata against Git's remote HEAD and uses a lease on the
   exact approved ref. Existing branches require visible proof of an active
   default-branch update ruleset without bypass actors. If GitHub conceals
   bypass information from the App, configure the separate verifier below.
   Existing-branch previews created before verifier support need a fresh preview.
3. If a push response is lost, use `/project publish-status <preview-digest>`
   to reconcile the exact activity. An uncertain push fences further writes to
   its branch. Status checks never repeat the write.
4. Historical pull request previews, approval claims, and receipts remain
   readable through publication status. Before live qualification, remove the
   Pull requests permission from the GitHub App and its installation, and
   revoke or wait out any previously issued tokens with that permission.

### Optional verifier for a redacted ruleset

Separately authorize a short-lived fine-grained GitHub token limited to the
single selected repository, with Administration write and implicit Metadata
read. GitHub requires ruleset write access to return bypass actors. The token
can administer that repository if compromised. Only the verifier receives it.
Its code makes fixed GET requests to GitHub over TLS. Use the same trusted
candidate image as the publisher and reserve host UID/GID 20003 for this
verifier. The verifier and publisher must see each other's distinct Unix
credentials. The owner and coder must have neither identity.

Create a `ruleset-verifier` directory under the publisher's existing
`EMURU_PUBLICATION_KEY_PARENT`, owned by UID 20003 and GID 20002, mode `2750`.
Use a separate credential directory with UID/GID 20003 and mode `0700`,
outside the publisher, owner, coder, source and vault mounts. Store the token
as a regular, single-link `token` file owned by UID 20003, mode `0400`. Save the absolute credential directory path as
`VERIFIER_CREDENTIAL_DIR` in the deployment bindings only after separate
authorization. Wake selects the verifier profile from the publication Compose
file and waits for its socket before starting the worker. Sleep stops it.
The existing repository name and numeric ID select the verification target.

The publisher verifies the peer and requests a fresh observation at branch
admission, preview and push. The verifier rereads the token on each request.
Stop the verifier and revoke its token to disable the path. Wake recovers a stale verifier socket under its exclusive lock. Missing, revoked, mismatched and
expired evidence all refuse an existing-branch update. A changed ruleset
requires a fresh preview and review approval.

Keep the default branch and ruleset configuration stable during publication.
GitHub enforces the active ruleset when it receives the push, and the Git lease
checks the reviewed working ref. GitHub provides no transaction that locks
the ruleset across the verification request and the push. Concurrent
administrative changes after the last read can change what GitHub enforces.

For a separately authorized rotation window, pause publication, install the
replacement key atomically, and verify it under the publisher identity using
the same Compose files and the following command.

```bash
docker compose exec -T publication /opt/emuru/.venv/bin/python -I -B   -m emuru.projects.publication_service verify-identity
```

After successful metadata-only verification, retire the old key in GitHub.
An unconfirmed token revocation fences new credential use until the reported
expiry. Suspend the installation in GitHub on suspected compromise.

## Container deployment

**New installations only.** Before initialization, inspect existing profiles,
histories, vault bindings and deployment metadata. If state already exists, use
[updates and rollback](#docker-updates-and-rollback); never overwrite it with a fresh profile.

1. Install the development dependencies and fill the owner-owned, mode-0600 root
   `.env` as described in README. Set the absolute Git vault path and owner ID.
2. Select a private model route. The current picker requires an accessible Ollama
   daemon for the installed local candidate. Only an Ollama primary also
   needs a cloud model in that inventory.
   The candidate is retained configuration only: selection does not download weights,
   qualify a model, or enable automatic local inference. Replace `LOCAL_MODEL` with its installed ID.

   ```bash
   install -d -m 700 "$HOME/.local/state/emuru"
   uv run --frozen python scripts/hermes/ollama.py --list
   uv run --frozen python scripts/hermes/ollama.py \
     --route "$HOME/.local/state/emuru/route.json" \
     --provider groq --primary openai/gpt-oss-120b --local-candidate LOCAL_MODEL
   ```

   Groq is the default. To switch providers, replace both the provider and
   primary model with a matching selection for `gemini`, `openai-api` or `ollama`.
   Keep the Groq key exclusively in the owner-owned mode-0600 workspace `.env`. Groq launch
   uses a temporary mode-0600 secret on verified `/dev/shm` tmpfs, mounted only
   into LiteLLM and removed afterward; it never copies the key into deployment
   state or exports it to generic native launchers. Linux with local Docker and
   accessible `/dev/shm` tmpfs is required. Bounded development qualification is
   not a release claim or permission to activate an existing deployment. Confirm
   global ZDR and the Free plan for the actual key's organization before use.
   An existing reviewed route can be supplied instead of running the picker.
3. Review the selected vault and approved features. On an empty installation,
   `./scripts/service/wake.sh` uses the selected route and provisioned workspace
   credentials to prepare private bindings, the profile, guidance and pinned
   services. On a configured installation the same command uses the saved
   deployment. Restore the bindings from backup if existing state has lost them.
   Production activation requires separate operator approval.

Private state defaults to `$HOME/.local/state/emuru/container/`. Explicit
`container.py --home /absolute/private/home --route-source /absolute/route.json init`
remains available for custom provisioning. Subsequent wake uses the saved home.
Generated bindings remain in ignored `infra/docker/deployment.env` in this checkout.
Root `.env` changes do not rotate existing runtime credential copies. Process
environment values take precedence during initialization; never print secret values.

## Start, stop and status

```bash
scripts/service/status.sh
scripts/service/wake.sh
scripts/service/sleep.sh
```

- **Status** is read-only. `READY` requires fresh worker and cloud-primary evidence;
  healthy infrastructure or old logs are insufficient. `UNKNOWN` means evidence is
  missing, stale or inconclusive; `STOPPED` confirms stopped services.
- **Wake** validates bindings, image/profile compatibility, cloud routing and poller
  exclusion. A new worker must reach `EMURU READY`. A running worker is left alone;
  repeating wake checks service state, the worker checkpoint and inference observations.
  Missing, stale or degraded evidence returns a nonzero exit. A stopped wake may build a missing
  application image and synchronize reviewed guidance/managed tool registration.
- **Sleep** closes intake and drains the active turn, allowing up to 600 seconds
  plus cleanup within a 660-second stop window. It confirms worker exit before
  stopping inference. Do not force-kill or bypass the lifecycle with raw Compose.

Services use `restart: "no"`. After reboot, inspect status and wake manually.
Never start a second poller or use plain `hermes gateway` to bypass the guards.

For profiles explicitly enrolled in project supervision, sleep/down first commits
a profile-wide sleep fence. New Scout, coder and reviewer admissions then refuse;
an already admitted stage retains its original bounded allowance. Active,
uncertain or uninspectable project work refuses sleep before any service stops,
even when Compose has no `emuru` container. The fence survives refusal or interruption.
Inspect, cancel, wait or explicitly clean up through the existing project commands,
then retry. Process stop alone does not resolve unknown effects.

Wake inspects project state before starting services and never launches project
work. Compatible services may start for diagnostics while the fence remains.
After verifying the actual release, wake clears only the sleep fence when idle is
proven, including when conversation services already run. Holds, revocations,
deadlines, reservations and uncertain effects remain. Source/image/pin/schema
mismatch cannot clear the fence. Incompatible old executors cannot synchronize
or roll back supervised state; preserve the newest board, WAL/SHM, grants,
receipts and artifacts together.

## Owner-approved proposals

Inbox capture works without broader mutation permission. To enable project/task
proposals, an operator must first drain the worker and approve a private
`profiles/emuru/mutation-policy.json` matching `vault-target.json`. In Docker the
selected vault path is `/state/vault`; a typical policy is:

```json
{"enabled":true,"roots":["10_Projects","20_Areas","30_Resources"],"vault_path":"/state/vault"}
```

Keep profile directories mode 0700 and policy/target files mode 0600, owned by the
operator. Missing, disabled, malformed or mismatched policy denies proposals.
Wake synchronizes the policy-selected tool registration; verify availability in a
fresh `/new` session. Disabling proposals also requires a drained profile update.

Review the entire delivered preview and pause all external vault writers before
Accept or `/apply <proposal-id> writers-paused`. Reject cancels an unstarted draft;
replying with edits or `/revise` requires fresh approval. Silence does not apply.
Deletion, rename and multi-note transactions are unsupported. Use `/propose-new`
only for an intentional new request, not to retry an uncertain mutation.

### Project specifications (v0.5.1)

Ask “Plan a small Python price-summing tool” or “Continue project X: prepare the
next work specification.” EMURU searches for the canonical note, opens current
content, and drafts goals, non-goals, constraints, ordered tasks, planned checks
and expected results, security restrictions, and unresolved decisions. Supply an
exact existing note path when names are ambiguous. Repository selection may remain
unresolved; a note's repository text grants no filesystem access.

With an enabled, bound mutation policy, review the stored creation or anchored
update through the existing approval flow. Without proposal capability, the plan
is an unstored text draft. Repeat requests should reuse the note/proposal; inspect
current note content before requesting a fresh revision. Existing task IDs and
unrelated manual text must survive an update.

This milestone plans only. Commands in acceptance criteria have not run. Note
approval does not authorize execution, create board tasks, or start workers.
`emuru.projects.spec` validates and renders the compact planning projection for
integration callers and synthetic checks; it is not an additional MCP tool or a
validator for arbitrary free-form Markdown. Live model adherence needs separate
owner smoke acceptance.

### Manual project tracking (v0.5.2)

After the owner applies a project spec proposal, send
`/project track <applied-spec-proposal-id>` in the owner's private chat.
This separate action creates native Hermes Kanban cards; note approval alone
does not create cards. Use `/project status <applied-spec-proposal-id>` to see
durable card IDs, task labels, native states and parent IDs. `/status` still
reports Telegram queue/health. No model turn or second poller handles these controls.

Tracking requires an enabled mutation policy bound to the selected vault, an
owner/bot-bound applied receipt, and a canonical note under a policy-approved root. The approved snapshot
must contain one `- Spec: <id>` line and one `## Tasks` section in M1's format:

```markdown
- [ ] Task description — status: todo ^task-example-first
  - Planned check: python -m unittest; expected: Zero exit
```

Each task needs a unique ID and at least one planned check. Unsupported or
ambiguous Markdown fails closed; prepare and approve a suitable spec first.
Tracking checks that the current note still matches the receipt's full revision.
A changed spec for an already tracked project requires explicit reconciliation;
M2 refuses it rather than rewriting existing cards. Status flags changed notes.

The sole tracking board is private `<profile-home>/emuru-projects/kanban.db`
(including native SQLite sidecars), persisted by the existing profile bind.
Card bodies hold schema-1 receipt/revision/task bindings; native Kanban owns all
task state. Repeated tracking reuses IDs, including archived cards. A retry after
an interrupted partial creation fills missing cards. There is no global transaction
with the vault. Back up the whole stopped profile, never only the main DB file.

Cards start blocked and unassigned. `kanban.dispatch_profiles: []` permits no
worker claims. Model-facing Kanban, shell, file and coding tools remain disabled.
Existing dependency edges appear in status; M1's ordered tasks do not imply edges.
Native `done` does not prove tests, independent review or project completion.
For diagnostics, inspect the command's refusal and current receipt/note first;
do not edit native SQLite tables, unblock cards or enable dispatch to bypass it.
The normal stopped-profile update adds the empty allowlist to older stock
profiles and refuses an existing nonempty allowlist. No live profile is modified
by implementation tests.

### Verified result capture (v0.5.7)

Use only after a separately authorized task has a genuine verified coder/check
result and an independent approving review. The applied spec, original task and
review-run IDs must match the current source/image/catalogue/repository evidence;
`done` alone, a baseline SHA or model prose is insufficient. Obtain the exact IDs
from the original native task/review evidence and owner-private status; never
infer the latest review or reuse demonstration IDs.

In your configured owner's private bot chat, send:

```text
/project capture <applied-spec-proposal-id> <native-task-id> <review-run-id>
```

Include all three IDs, including the numeric review-run ID. This requests a
preview only. It launches no worker and applies no note. Capture resolves the
original bound note and reads its current content. If the task line cannot be
selected uniquely, resend with a second literal line:

```text
/project capture <applied-spec-proposal-id> <native-task-id> <review-run-id>
anchor: <one exact existing task line including checkbox and block ID>
```

Use one existing complete `- [ ] ...` / `- [x] ...` task line, not a path or new
heading. There must be exactly one matching line. The result detail is added
beneath it without changing task state or unrelated content. Current output names
artifact/diff/check evidence and explicitly retains fixed Monty qualification
limits; no task result Git commit is produced.

Review the **complete** delivered preview. Pause Obsidian, synchronization and
other vault writers, then send a separate exact approval using the values from
that preview:

```text
/apply <capture-proposal-id> writers-paused <approval-digest-prefix>
```

Use the displayed 16-character digest prefix or the transport's exact Accept
instruction. Earlier setup/execution/capture authorization is not this approval.
Incomplete delivery, wrong bindings, stale revision, changed evidence or a missing
writer-pause assertion cannot publish. Generic `/revise` cannot rewrite a verified
capture into model-authored result prose.

To reject the draft, use its rejection control or
`/reject <capture-proposal-id> <approval-digest-prefix>`. Repeating ordinary
capture returns the existing pending proposal or terminal outcome; it does not
reopen rejection/expiry. For a genuinely fresh preview after a closed rejected,
expired, stale or `not_applied` generation, send a **new** authenticated message:

```text
/project capture-new <applied-spec-proposal-id> <native-task-id> <review-run-id>
/project capture-status <applied-spec-proposal-id> <native-task-id> <review-run-id>
```

These are separate commands: `capture-new` requests renewal; `capture-status`
only inspects existing linkage/outcome. Renewed content needs a fresh exact
approval. An applied result returns its historical receipt even after a later
human edit; it does not restore old note bytes or create another result.

After approval, distinguish `applied` from `index_pending`. Saved-note publication
is not repeated to repair indexing: use the existing indexed-read/recovery path
and confirm indexed readback separately. For `prepared`, `not_applied`,
`quarantined` or uncertainty, preserve receipts, current note and original
artifacts and investigate before any new request. Never edit journal rows or
replay workers to clear a capture refusal.

New profiles include capture linkage. If an existing profile reports
`Explicit proposal schema upgrade required before capture.`, stop intake and all
project stages, take a complete stopped backup and approve the narrow schema
upgrade. The existing operator API is `emuru.deployment.upgrade_proposals` (module
command `python -m emuru.deployment proposal-upgrade`, with `HERMES_HOME` set to
the selected profile **inside the verified maintenance container**). It preserves
a private journal backup and accepts only known old schemas. This is not a
`container.py` subcommand or an instruction to run the application on the host.
Do not reinitialize a profile, delete linkage or force an old image to accept new
state. Permanent-host migration/activation still requires its separate plan.

### Read-only repository scout (v0.5.3)

Scout execution is an explicit local owner action. Telegram tracking and note
approval do not authorize it. Run the dispatcher as your normal unprivileged
Docker-capable user against the existing M2 profile. The separate
Scout uses the `x-emuru-scout` template in `infra/docker/compose.yaml` to
launch a separate, one-shot project. Normal wake/sleep leaves Scout idle.
It runs fixed first-party inspection code, without model calls or project tooling.

Prepare a private, owner-owned mode-0600 JSON policy outside the repository:

```json
{
  "schema": 1,
  "repository": "sample",
  "path": "/absolute/path/to/approved-repository",
  "baseline": "REPLACE_WITH_EXACT_40_CHARACTER_HEAD",
  "files": ["README.md", "src/app.py"],
  "tasks": ["REPLACE_WITH_TRACKED_NATIVE_CARD_ID"],
  "timeout_seconds": 30
}
```

Use the task ID from `/project status`, not an ID inferred from note prose.
Set baseline from `git -C /absolute/path/to/approved-repository rev-parse HEAD`.
Review every selected file: select no credentials or private notes. Dotfiles,
secret-key extensions, traversal, symlinks, submodules and linked Git worktrees
are refused. Files must be committed UTF-8 text, at most 100 selections, 256 KiB
per file and 2 MiB total. Working-tree edits are excluded. Repository HEAD must
still match the policy. Changes to task/baseline/selection/budget require explicit
policy review. No install, test, shell command or remote Git operation is authorized.

Build the current source-verified image through the normal image/update workflow
first. Scout refuses an absent/mismatched image; it never silently builds or pulls.
Then run:

```bash
uv run --frozen python scripts/hermes/scout.py \
  --home /absolute/path/to/existing/profiles/emuru \
  --policy /absolute/path/to/private/scout-policy.json \
  --task t_REPLACE_WITH_NATIVE_CARD_ID
```

Successful dispatcher stdout is one JSON document followed by a newline; image
verification must not add its identity confirmation to stdout. Refusal diagnostics
go to stderr with a nonzero exit. The result distinguishes `done` reconnaissance
from `blocked`/`uncertain`.
Only the new reconnaissance card completes; the coding task remains blocked.
Reports contain selected file paths, sizes, line counts, SHA-256 hashes, directory
map and bounded suggested next steps. They contain no source text, semantic review
or test results. The result includes repository label, exact baseline, report hash,
native run and attachment IDs under `evidence`. Top-level `run` is the current
active native run, so it is `null` after completion; `evidence.run` retains the
completed run ID. `/project status` shows this evidence separately.
Reports persist at `<profile-home>/emuru-projects/scout-artifacts/<sha256>.json`;
back up the whole stopped profile, including board sidecars and artifacts.

Repeat delivery returns the existing card/receipt without another inspection.
After interruption, inspect the native claim and report files before any operator
reconciliation. A running/ready scout anywhere on the board prevents another
claim, even with a changed grant. A blocked scout also prevents new grants until
the owner independently confirms no scout container is running and reconciles
the reconnaissance card through native APIs (for example, archives that card).
The same archived grant is never re-executed. No automatic expiry/reclaim, retries or general
dispatcher is enabled. A handled failure blocks its exact run. A killed runner
can leave an uncertain native run even after the bounded worker has exited.
Do not edit SQLite, reuse stale run IDs or mark code complete to clear the block.
For opt-in hold/continue/cancel, see [project supervision](#project-supervision-v056); uncertain effects still require proven cleanup.

Disposable acceptance (no real profile/vault or provider needed):

```bash
uv run --frozen python scripts/hermes/scout-check.py
```

### Native repository coding

The intent-driven Hermes coder is the sole repository execution path.
Production coding stays disabled. The base Compose configuration defaults to
`EMURU_REPOSITORY_INTAKE=0`. Keep the repository dispatch overlay out of production
until the separate live qualification is accepted.

The offline test uses a disposable profile, a local Git repository and a
network-disabled restricted worker. Synthetic model responses drive native
Hermes file tools, enrolled checks and independent review. Repository status
reports the verified patch. Vault capture requires its own note approval.

```bash
bash tests/fixtures/repository-dispatch.sh <local-emuru-image>
```

#### Historical claims and evidence

Preserve the stopped profile, private Kanban database and sidecars, supervisor
receipts, grant folders, attachments and capture journal. An old claim can
remain unresolved after its process exits. Native dispatch requires terminal
ownership proof, and restart cannot replay a historical admission. Investigate
exact recorded runs and resources using the preserved copy. Reconcile unresolved
records through a vetted offline procedure before enabling native dispatch.
Deleting an uncertain card, receipt or grant folder removes evidence and can
conceal live ownership. Supported rollback refuses snapshots with retired
launchers.

| Retained reader | Consumers and persisted dependencies | Removal condition |
| --- | --- | --- |
| Repository status and lifecycle validators | Private repository status, native dispatcher and stop. Read repository intent and stage receipts, retained result digests, Kanban keys and owner request IDs. Native status can render old journal results and detect old engines. Orphan cards use a small owner-bound lookup because they lack an intent receipt. | Archive orphan bindings and migrate consumed attempt IDs, ownership outcomes and older receipts into an equivalent checked record. |
| Coder board and supervisor projections | Project status, native dispatch exclusion, Scout admission and sleep/wake. Read attempt grant/intent and process receipts, Kanban task/run bindings, and supervisor admission and teardown proof. Native intent status cannot reconstruct manual grant claims. | All legacy claims are reconciled and terminal ownership is recorded in the supported journal. Archive historical status and its evidence. |
| Historical review and result verification | Project status, continuation inspection and the vault capture verifier. Reopen old grant, snapshot/diff, check and review packet/receipt bytes against exact Kanban runs and attachments. The saved build identity is receipt evidence. | An equivalent archive can independently verify the original evidence digests and preserve capture bindings and applied receipts. |
| Continuation and batch accounting | Project inspection, control receipts, existing Scout allowances and historical review verification. Read immutable bindings, allowance manifests and consumed supervisor counters. | Migrate existing Scout entitlements, consumed authorization and old predecessor/capture bindings without renewing any allowance. |

### Project supervision (v0.5.6)

Supervision is opt-in for an existing, separately authorized Scout policy. Run
enrollment as the unprivileged Docker-capable operator with an existing verified
current-source image. Use the private Hermes profile directory and original
tracked task ID.

```bash
uv run --frozen python scripts/hermes/supervisor.py \
  --home /absolute/private/profile --vault /absolute/vault \
  --policy /absolute/private/scout-policy.json --task NATIVE_TASK_ID \
  --stage scout --owner NUMERIC_OWNER_ID --bot NUMERIC_BOT_ID
```

The enrollment deadline is at most 24 hours and expires across reboot.
Historical coder enrollments remain visible in project status with retired
authority and their original counters.

In the authenticated owner's private Telegram chat:

```text
/project status <applied-spec-proposal-id>
/project hold <applied-spec-proposal-id> <native-task-id> <control-token>
/project continue <applied-spec-proposal-id> <native-task-id> <control-token>
/project cancel <applied-spec-proposal-id> <native-task-id> <control-token>
```

Copy the exact current token from status; inspect status again after a transition
or stale-token refusal. Status is read-only and distinguishes native outcome,
control state, verification, stop evidence, original deadline and reserved totals.
Missing provider usage is `unavailable`, not zero consumption.

- **Hold:** refuses new admission; an already admitted stage may drain its original
  remaining allowance. It does not stop an active stage immediately.
- **Continue:** clears only a valid hold with no uncertainty/incompatible fence
  and available original budget. It launches nothing and cannot revive revoked,
  expired, attempted or uncertain work.
- **Cancel:** revokes enrollment and requests stop, including blocked inference or
  checks. Stop must be independently proven; reservations and uncertain effects
  remain. Completed outcomes are unchanged. Repeated delivery reuses its receipt.

After continue, explicitly invoke the existing Scout launcher. For a historical
coder enrollment, hold and cancel record restrictions against the existing
identity. Continue cannot reopen that enrollment.

Sleep/down fences new Scout and native repository stages before checking active work.
A refused shutdown keeps that fence even if no conversation container exists.
Inspect exact ownership and stop evidence before retrying. Wake clears only a sleep
fence after compatible actual-release verification and proven idle state. Hold,
revocation, deadline, budget and uncertainty persist. Incompatible rollback must
refuse; retain newest profile, board/sidecars, grants, supervisor facts and artifacts.
See [service lifecycle](#start-stop-and-status).

The bounded project allowance is one Scout, two coders/two reviewers and 1,920
reserved seconds, with the original 1,800-second coder/reviewer loop inside it.
Metadata is capped at 1 MiB with emergency restriction capacity. Status reports
reservations, not measured consumption or a guaranteed provider spend ceiling.

### Resource limits

| Resource | Ceiling |
| --- | --- |
| Enrollment | 24 hours, monotonic and boot-bound |
| Stable project | One Scout, two coders and two reviewers, 1,920 reserved seconds, with a 1,800-second coder and reviewer loop |
| Stage time | Coder 600 seconds, reviewer 300 seconds, Scout 120 seconds |
| Iterations and checks | Coder 12 and reviewer 4 per stage, 24 and 8 per loop. Four checks per coder and eight per loop, 60 seconds per check |
| Captured output | 64 KiB per check or reviewer, 256 KiB per coder, 640 KiB per loop |
| Artifacts | 8 MiB per coder, 17 MiB per loop, 64 KiB per Scout report |
| Reviewer | 256 KiB complete input, 64 KiB output, 32 KiB strict verdict |
| Selected files | 100 committed UTF-8 files, 256 KiB each, 2 MiB total |
| Workers and checks | One CPU, 512 MiB, 64 PIDs, fresh scratch of 64 MiB and 1,024 inodes |
| Supervisor metadata | 1 MiB with a 4 KiB emergency reserve, 4 KiB per receipt, and a 3,500-character status projection |

Reservations are charged before claim and retained after crashes or cancellation.
Batch reservations apply a cumulative limit. Execution remains serial.

## Troubleshooting and recovery

| Symptom | Action |
| --- | --- |
| `UNKNOWN` or failed wake | Inspect current private diagnostics, bindings and credentials. Do not infer readiness from old READY logs. |
| Cloud failure | Restore the selected provider/key/connectivity. There is no automatic local fallback or request replay. |
| Empty vault results | Check the saved target and allowed roots. Do not copy fixtures into the real vault or broaden access. |
| `saved; indexing pending` / `index_pending` | Keep the saved note. The next indexed read attempts repair; do not repeat the write. |
| Capture refused | Verify all three exact IDs, current evidence/source/image and policy. Missing or changed proof cannot be repaired by editing receipts. |
| Stale proposal | Read the current note and obtain a fresh preview and approval. |
| `not_applied`, `quarantined` or uncertain delivery | Inspect current note bytes and durable receipts before any new request. Do not reset the queue or edit the journal. |
| Unauthorized Telegram access | Verify the numeric owner ID and private chat. Use private text or a new microphone recording. Groups and other media are unsupported. |
| Schema/profile mismatch | Stop and review compatibility. Do not migrate, rewrite policy or replace state to make startup pass. |

Conversation history survives restart; `/new` preserves earlier transcripts.
Queued work survives shutdown. Completed, failed and ambiguous started work is not
replayed. Telegram input older than one day is skipped. Keep credentials, queues,
journals, transcripts and private diagnostics out of Git and public reports.

## Docker updates and rollback

Production changes require explicit approval. Pause owner intake and external vault
writers, drain with `sleep.sh`, and take a complete stopped backup before changing
code or bindings. Back up the vault, whole profile/history, queues/receipts, mutation
journal and SQLite sidecars, credentials, state/runtime/cache, sources and release
metadata together, including `infra/docker/deployment.env`, the publisher database
where configured, and the separately protected credential stores. Verify an isolated restore before permanent-host cutover.

Normal wake updates a stopped deployment from the current checkout. It does not
fetch Git changes, enable mutation policy or migrate queue/journal databases.
A rollback selects an already retained, compatible source/image using newest state:

```bash
uv run --frozen python scripts/hermes/container.py \
  --home /absolute/private/home rollback --source VERIFIED_SOURCE_SHA256
```

Rollback never builds, downgrades schemas or restores an older queue. Missing or
incompatible images, pins, schemas or profiles block it. If no suitable target
exists, preserve newest state and prepare a reviewed fix-forward. A comment-only
alternate cannot recover from shared application bugs. Never merge histories by
timestamp, delete receipts or overwrite newer effects with an old backup.
There is no supported systemd runtime or rollback path.

## Run tests

Offline checks complement live qualification and release acceptance.

Use [README's checks](../README.md#development) for routine development. For synthetic
MCP and offline profile/transport contracts:

```bash
uv run --frozen python scripts/hermes/vault.py check
uv run --frozen python scripts/hermes/vault-profile.py --offline
uv run --frozen python scripts/hermes/telegram.py --offline
```

Full Docker acceptance uses disposable state and synthetic provider/poller behavior:

```bash
uv run --frozen python scripts/hermes/container-check.py
```

It requires Docker, pinned infrastructure images and a built acceptance image
(`emuru:latest` or `EMURU_TEST_IMAGE`); see [CI](../.github/workflows/ci.yml) for preparation.
It owns the native suite and wake/update/rollback drill; do not also run `wake-check.py`
in the same pass. Live provider checks are opt-in.
MCP integration tests need local socket IPC; sandbox `EPERM` requires a permitted
rerun, not increased timeouts or skipped tests.

### Continuation inspection and binding

Use `/project inspect <applied-spec-proposal-id>` or append an explicit comma-separated
selection of approved task labels. Inspection reads snapshots, displays exact task
contracts, anchors, historical mappings and dependencies, and returns the complete
`/project bind <proposal> <labels> <selection-token>` command. Bind confirms those
exact bytes; changed note scope requires a new approved specification. Unique legacy
anchors require this explicit confirmation and are never rewritten with invented IDs.

Before binding, stop the profile and its workers using the existing sleep/stop
workflow, then run `uv run --frozen python -m emuru.deployment continuation-upgrade`
in the selected profile environment. The command checks idle ownership, retains
`emuru-projects/continuation-backup.json` and its exact upgrade recovery marker,
and preserves historical ledger records. Startup never migrates state. Keep the
backup and recovery marker; older executors must refuse this profile.

Repeat the original authenticated bind after an interrupted write; only missing
cards, edges and receipts are filled. Inspection and restart never repair state.
Cards stay blocked. Binding allocates no allowance and launches no worker.
Native done/archived and a checked note line never establish verified completion.

### Historical continuation batches

`/project inspect <proposal>` shows retained batch digests, spent and remaining
counters, expiry, and verified predecessor evidence. Existing batch restrictions
remain in force. New coding allowances and grant launches are retired. The
review and capture readers still validate recorded schema-4 inputs and native
review runs for historical results.

### Continued result capture and recovery

After independent review, use `/project capture <spec-proposal-id> <task-id>
<review-run-id>` in the authenticated owner's private chat. Keep the command on
one line. A confirmed current-revision alias resolves to the original card,
proposal and reviewer run; it does not create another completion identity.
Changed contracts require their own bound card and verified result. If the stable
anchor is unavailable, supply a second line, `anchor: <exact existing task line>`.
The line must match uniquely. No checkbox, block ID or unrelated human bytes are
rewritten.

Review the complete delivered preview, pause Obsidian and other vault writers,
then send a separate approval with the displayed 16-character digest prefix.

```text
/apply <capture-proposal-id> writers-paused <approval-digest-prefix>
```

Before the first write, the pinned-runtime verifier reopens the grant, composed
input, predecessor evidence, independent native reviews and terminal result.
Missing or altered evidence refuses application. A changed note requires a fresh
preview and approval. Preserve the receipts and artifacts when investigating a
refusal.

Use `/project capture-status <spec-proposal-id> <task-id> <review-run-id>` to read
retained capture state. Repeat capture after a lost acknowledgement to recover the
same proposal. After rejection, expiry, a stale preview or `not_applied`, use
`/project capture-new <spec-proposal-id> <task-id> <review-run-id>` in a new
authenticated message. Confirm a unique anchor and approve the new preview.
Applied receipts remain available after later note edits or loss of old execution
artifacts. `index_pending` means the note was saved. Recover the receipt and
index with the operator command below, then confirm indexed readback with
`vault_search`. Index recovery preserves note bytes and mtime.

```bash
uv run --frozen python scripts/hermes/vault.py mutation-recover \
  --profile-home "$HERMES_HOME" --vault "$VAULT"
```

Use `/project inspect <applied-spec-proposal-id>` after restart. It reports
native status, verification, restrictions, reservations,
binding recovery and capture proposals separately. Pending capture is not note
publication or project completion. Restart preserves partial binding and batch receipts. Follow the status instructions for an interrupted authenticated binding.
Capture refuses new entries when its 1 MiB metadata budget is exhausted or
when the binding or anchor exceeds 4 KiB. The supervisor has a separate 1 MiB
metadata budget with a restriction reserve.
Preserve the complete stopped profile, journal, board, continuation manifests,
allowances and artifacts for upgrade or rollback; never prune history to make a
request fit. Qualification covers disposable native/container execution with
synthetic owner requests and provider responses. Live Telegram delivery, provider usefulness,
manual owner acceptance and production deployment remain outside this scope.
