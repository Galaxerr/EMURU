# Ticket 06 live qualification

## GitHub and owner-chat preflight

GitHub API version `2022-11-28` verified the App and the selected-repository installation against the pinned personal owner. The replacement installation had Contents (write), Metadata (read), and Repository creation (write). Pull requests access was absent. The prior installation returned HTTP 404, and the documented one-hour lifetime of its last possible installation token had elapsed. Qualification minted and revoked an exact creation-only token. The replacement installation pin was applied to the disposable image only.

The owner verified both names were unused. The previously qualified private Telegram bot had no webhook, and the disposable stack was its only poller. The vault, profile, repository checkout, and publisher journal were disposable. Only the publisher mounted the App key.

## Explicit repository creation

Authenticated private owner update `595629724` requested `emuru-native-qualification-01`. Separate owner update `595629725` approved the exact preview. The publication journal recorded private repository ID `1475566523`. After the owner selected the repository in the App installation, an independently scoped read credential verified initialized `main` at `3c3aa49dc67bebb79b66d540bc0e59ae25be5a05`. The initialized baseline is retained as a local Git bundle.

## Project-note offer

The disposable vault contained an earlier Inbox note for `emuru-native-qualification-02`. It was preserved. Reconciliation found no corresponding project-root note, validated proposal, save receipt, creation offer, or creation approval.

The first requests encountered Groq `tool_use_failed` and temporary tokens-per-minute exhaustion. The quota rejection reported an 8,000-token ceiling, 6,822 tokens used, 7,470 requested, and a 47.19-second retry interval. The denied request fit in a fresh minute. After pacing was enabled, owner update `595629732` reached Groq twice, 58 seconds apart. A vault search completed, then Groq returned `tool_use_failed` on the continuation. No quota rejection, note proposal, or repository offer was recorded for that update.

## Reviewed repository edit

Owner update `595629733` enrolled the first repository for one bounded native coder run. The worker started with networking disabled. Owner update `595629735` resolved the enrolled repository. Groq accepted both inference HTTP requests, and the first used 7,434 tokens. The second returned an empty inference response that the existing gateway rejected. No edit plan, coder reservation, push preview, or branch write was recorded for that update.

A temporary reduction of the disposable vault tools failed the native readiness check because repository intake requires the active vault binding. The required profile was restored. Once native polling resumed, it processed owner update `595629737`. Its first two Groq calls used 7,420 and 7,486 tokens. The model supplied a named repository with an implicit resolver source, which the tool rejected. It then searched the vault. Groq returned HTTP 413 on the next request because it required 8,075 tokens against an 8,000-token ceiling. This was an oversized individual request. Waiting for another minute would not have changed the outcome.

An independent repository-scoped check confirmed that the private repository still had its initialized `main` SHA and no `qual/ticket06` branch. The production branch-name guard rejected `main`, which was also the live repository's current default. This was a read-only guard check.

Owner update `595629739` supplied the resolver source explicitly. Groq completed a 7,451-token call without invoking the repository tools. The enrollment remained at generation 1, with no edit plan, coder reservation, reviewed result, or push preview.

## Pacing verification

The disposable gateway serialized Groq chat calls, including tool continuations. It used the provider's token-reset and Retry-After headers and a 61-second fallback when reset information was unavailable. Each admission allowed one upstream HTTP attempt. The gateway kept request bodies and credentials out of its pacing telemetry. [Groq rate-limit headers](https://console.groq.com/docs/rate-limits)

An offline check in the pinned LiteLLM image covered streamed and JSON completions, timing, temporary minute-quota exhaustion, oversized individual requests, daily quota exhaustion, and refusal of extra upstream calls. It exercised the numeric HTTP 413 format observed live. The stock Groq gateway fixture also passed. Those checks used synthetic responses. The production gateway and Hermes profile were outside the pacing change.

## Final reconciliation

The publisher retained one creation receipt and zero push previews. The vault journal contained three project-note requests and zero proposals, bindings, or save receipts. The supervisor journal contained only the active enrollment. A final repository-scoped read confirmed that `main` still matched the initialized SHA and that `qual/ticket06` was absent. The stack was drained, and Docker reported zero remaining disposable containers and Compose networks.

The second creation through a project-note offer, reviewed working-branch publication, and end-to-end rejection with a reviewed candidate remain open.

## Production follow-up

The production route intentionally disables automatic retries and recovery. It lacks quota admission shared across inference calls and lacks a structured distinction between Groq minute exhaustion, oversized calls, and daily exhaustion. The repository dispatcher also has a 60-second response timeout that can conflict with a conservative pacing interval. Production handling should account for these deadlines and retain the single-attempt policy for each admitted call. The live failures also exposed a need to bound the complete continuation request against the provider's per-request ceiling and to surface tool-protocol failures distinctly from quota failures.
