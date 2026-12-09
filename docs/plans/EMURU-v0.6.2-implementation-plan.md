# EMURU v0.6.2 implementation plan

**Status** — Approved design for implementation. v0.6.1 remains the current release.

## Telegram conversation

A clear edit request in the private owner chat authorizes preparation within the enrolled repository’s scope and budget. Resolve the repository from the request or unambiguous conversation context. Use the named permitted branch or the repository’s configured working branch. Before starting bounded work, deliver the acknowledgement and retain its durable receipt.

> On it, boss! I’ll [action] in [repo] on [branch]

When the target or scope is unclear, the working branch is missing, or the work exceeds the grant, ask a short question before preparing the change. Route ordinary requests for notes, repository creation, edits, publication, setup recovery, and revocation through conversation. The model interprets intent. Application code checks the target, authority, and revision before executing it.

Use concise natural speech throughout, including command responses, failures, and status requests. Keep request IDs, digests, raw receipts, and JSON in internal records. Display code and inline diffs in fenced code blocks, using Telegram’s preformatted entities to preserve literal content.

## Approvals and publication

Generalize the existing project-note approval mechanism. Every approval-gated action registers a named revision in one durable pool. The shared mechanism owns delivery, matching, expiry, supersession, and one-time consumption. Each action handler owns its effect and authority checks.

- Bind each delivered text or document proposal to its revision, owner, bot, chat, and Telegram message ID. A button or direct reply selects that exact revision. Preserve a pending approval from an earlier release only when its revision and delivery can be verified.
- An unthreaded acceptance or decline selects the sole active, unexpired proposal across all types. If several qualify, ask which one the owner means by name. A qualified response such as “yes, but use the other branch” requests a revised preview. Forwarded, expired, superseded, or duplicate decisions cannot authorize an effect.
- After review, send one code proposal with the repository, branch, complete unified diff, and Accept/Decline prompt and buttons. A note creation or edit uses the note path and its complete unified diff. Preserve action-specific safeguards, including the vault writer-pause confirmation.
- If the entire proposal fits within Telegram’s 4,096-character limit, show the diff inline. Otherwise send one complete UTF-8 `.patch` document. Put the repository and branch or note path, the question, and the buttons on that same message. Keep its caption under 1,024 characters.
- Code acceptance publishes the reviewed revision to the displayed remote branch. Recheck enrollment, revocation, and the expected remote head. The owner’s local checkout stays untouched. After confirmed success, send exactly the message below. Reconcile an uncertain outcome before retrying.
- Note acceptance applies the displayed revision and sends one natural confirmation. Omit the diff and status payload from that confirmation.

> I applied the accepted diff to the repository, boss! You can check out the changes here: &lt;commit_url&gt;

## GitHub creation and edit setup

The creation proposal names the repository, visibility, and preset working branch. Explain that accepting also configures this repository for reviewed edits, and summarize the operator preset’s file scope, work limits, and expiry. Each code change still requires explicit approval of its diff.

Record the new repository’s GitHub identity immediately. Bind setup, its EMURU-managed checkout, enrollment, and publication destination to that identity. Retain the selected-repositories installation boundary and verify repository-scoped Contents write access. Announce readiness only after remote write access and local edit authority both verify.

Track creation and setup separately. Retry transient setup failures, including propagation delays, within a bounded retry window. If setup remains incomplete after confirmed creation, send this recovery message:

> I created &lt;repo&gt;, boss, but I couldn’t finish setting it up for edits. Say ‘finish setting up &lt;repo&gt;’ to try again.

Both the conversational retry and the fallback `/project repository-enroll` resume setup against the recorded identity. Preserve the existing enrollment and revoke command forms. A retry must respect any subsequent revocation.

## Acceptance checks

| Scenario | Expected result |
| --- | --- |
| Clear request, ambiguous target, missing branch, or exceeded budget | Bounded work starts after the named acknowledgement. Cases needing clarification pause before preparation. |
| Note and code proposals coexist | Buttons and replies target delivered revisions. Bare assent asks which proposal. Qualified assent requests a revision. |
| Restart, legacy approval, stale reply, forwarded decision, or repeated delivery | Only an eligible, verifiably bound revision executes, at most once. |
| Complete proposal at the message limit or just over, including emoji and backticks | One readable proposal arrives. Its inline block or attachment contains the entire approved patch. |
| Note creation and edit acceptance | Each shows the full diff once and returns one confirmation after application. |
| Push succeeds, branch head moves, enrollment is revoked, or the remote result is uncertain | Only confirmed success produces the exact commit-link message. A stale or uncertain result cannot trigger a blind push. |
| Two bot-created repositories, delayed permissions, interrupted setup, and both recovery entry points | Each identity is created once. Setup resumes independently, write access and enrollment precede readiness, and revoke stops future work. |

## Ticket 07 — Single-command startup

Every supported version must retain `./scripts/service/wake.sh` as the
zero-argument startup command. The operator provisions credentials, the route,
the vault and explicitly authorized feature bindings once. Wake starts the
configured services, checks their prerequisites and returns failure for partial
readiness. Repeated startup must preserve work and independent approvals.
Acceptance exercises the operator script in a stopped disposable deployment,
missing prerequisites, dependency failures, repeated wake, sleep, updates and
rollback with the newest state.
