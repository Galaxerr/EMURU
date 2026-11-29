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

## Initial reconciliation

The publisher retained one creation receipt and zero push previews. The vault journal contained three project-note requests and zero proposals, bindings, or save receipts. The supervisor journal contained only the active enrollment. A final repository-scoped read confirmed that `main` still matched the initialized SHA and that `qual/ticket06` was absent. The stack was drained, and Docker reported zero remaining disposable containers and Compose networks.

At that checkpoint, the second creation through a project-note offer, reviewed working-branch publication, and end-to-end rejection with a reviewed candidate remained open.

## Production follow-up

The production route intentionally disables automatic retries and recovery. It lacks quota admission shared across inference calls and lacks a structured distinction between Groq minute exhaustion, oversized calls, and daily exhaustion. The repository dispatcher also has a 60-second response timeout that can conflict with a conservative pacing interval. Production handling should account for these deadlines and retain the single-attempt policy for each admitted call. The live failures also exposed a need to bound the complete continuation request against the provider's per-request ceiling and to surface tool-protocol failures distinctly from quota failures.

## Full-context token budget investigation

A network-disabled replay of the pinned Hermes runtime captured native request bodies with the actual vault MCP and repository tool schemas. Counts use the public GPT-OSS `o200k_harmony` tokenizer over the serialized request parts. Groq's internal rendering can differ. The gateway reserves 384 additional tokens for that rendering and checks the shaped request again after LiteLLM's provider transformation. The token vocabulary was hash-verified and mounted read-only. [GPT-OSS tokenizer source](https://github.com/openai/gpt-oss/blob/main/gpt_oss/tokenizer.py)

The first synthetic prompt measured 4,747 system tokens, but the native fixture's 64,000-token context setting shortened the SOUL file. Disposable live update `595629741` measured 5,952 system tokens, 21 current-message tokens and 1,848 schema tokens with no explicit completion cap. Local admission refused the request before any Groq HTTP call. A full-context synthetic capture measured 5,957 system tokens and the same 1,848 schema tokens. The first replay therefore understated the live system prompt by about 1,200 tokens.

The pinned Hermes toolset controls operate at profile or agent construction. The qualification retains its registered tools and narrows only what the model sees for each exact disposable owner request. Native context compaction can spend an auxiliary inference call and does not replace the full fixed prompt. The fresh-session boundary avoids that spend and leaves previous transcripts intact. Native MCP search and open support bounded results through `limit` and `max_chars`. The final note acknowledgment needs the persisted proposal metadata and receives it without a second copy of the note body in tool results. The original tool call and journal retain the full proposal.

The disposable filter omits digest-verified material about execution-spec formatting, factual and relationship queries, and manual board tracking for the two qualification requests. It carries their authorization and safety constraints into the scoped prompt. The project-note template, approval, and failure guidance remain in the prompt. Each tool phase exposes only the selected schema, and the note-creation schema exposes only the current operation's arguments. The stock handler and stock authorization checks still validate and execute the tool. A text response in place of a required tool is refused. [Groq local tool calling](https://console.groq.com/docs/tool-use/local-tool-calling)

The full-context network-disabled native fixture executed vault search and proposal, verified that the note was absent before approval, then applied an authenticated synthetic approval and observed the note-offer journal row. The pinned LiteLLM transport separately verified the tool-choice and completion caps, the drafts' original bytes, and refusal of a text-only reply in a required tool phase.

Authenticated update `595629743` executed the scoped search and open against the real disposable vault. The first request used 5,273 prompt and 55 completion tokens. The second used 5,576 prompt and 61 completion tokens. Its 304-token search result was followed by an open result that raised tool-result history to 706 tokens. The proposal phase was refused locally before any third Groq call. No proposal or application receipt was recorded. The revised projection keeps every search match path and the completeness metadata, keeps the source note text for drafting, and preserves the full originals in Hermes. The framing reserve was recalibrated to 192 tokens after the first two local input estimates exceeded the corresponding provider counts by 129 and 224 tokens.

After the revised filter, authenticated update `595629745` executed search, open and proposal. The three live requests used 5,100, 5,348 and 5,824 tokens respectively. The corresponding local bounds, including reserved completion and framing, were 5,837, 6,123 and 6,500. The vault stored one validated proposal bound to that request. The final acknowledgment exceeded the local budget before a fourth HTTP call or preview delivery. The bot's existing same-request lookup recovers the exact stored preview without invoking Hermes or repeating the vault proposal. Durable preview delivery should be independent of a final explanatory inference.

The request was then recovered using Telegram's native same-request preview lookup. Update `595629746` delivered the existing proposal without a new model call. Owner update `595629747` applied it. The saved note's bytes matched the applied receipt. That save produced the repository offer, which update `595629748` accepted. The owner separately approved the creation with update `595629749`. The publisher recorded private repository `emuru-native-qualification-02`, ID `1476763680`. The existing first creation and its separate approval remained recorded.

The next edit attempt used the renewed owner enrollment. The qualification filter initially rejected a missing terminal period locally. The normalized selector accepts that punctuation variant while preserving the same literal goal. Authenticated update `595629756` then executed the resolver and the preparation tool in 5,217 and 5,318 tokens. The resolver selected the correct repository. The model requested the unit check but omitted the required `check` operation. The native scope validator refused preparation, leaving no plan or coder reservation. The disposable preparation schema now requires the two already-enrolled operations, `check` and `edit`. Offline validation exercised the exact missing-operation regression.

## Reviewed working-branch publication

Owner update `595629758` ran the scoped resolver and planner against enrollment generation 3. The three planning requests consumed 5,465, 5,474 and 5,211 tokens. No additional plan step was required by the stock native admission path for this directly grounded, enrolled request.

The network-disabled restricted coder produced and verified attempt `a3d37bdb6a61281149ca8c973603047f`. The only changed file was `add_numbers.py`. The unit contract returned `[5, 0]` and exited successfully. The review accepted the same candidate. The execution journal finished with evidence digest `5d9bc2af8f491f5e57ce4255bdb042edd0760c1ee57d01d8acd560450af1228d`. The three coder requests consumed 1,874, 1,946 and 1,993 tokens. The JSON review used 552 tokens. The estimated request bounds included the coder's requested completion allowance and stayed at or below 6,500.

The publisher presented a separate preview for the new working branch. Owner update `595629759` approved it. The durable publication receipt recorded the reviewed commit on `qual/ticket06`. An independently scoped read credential fetched `bbd698c5b309984b794f67a055a71aad041b045b`, checked that its parent was the initialized baseline, and verified it changed only `add_numbers.py`. The live current default was `main`, still at `3c3aa49dc67bebb79b66d540bc0e59ae25be5a05`.

All 25 tests in `tests/test_repository_publication.py` passed. The tests include rejection of a current default with a different branch name and refusal after protected ref races. The qualification did not change the live repository's default branch.

The original authenticated private owner submitted `/project publish-push a3d37bdb6a61281149ca8c973603047f main` as update `595629760`. The live repository's current default was still `main`. The protected-target guard rejected it, leaving only the already-published working-branch receipt and no further preview. A scoped read reverified both refs after the refusal.

Ticket 06 qualification is complete. Both private creation receipts, the applied note, approved publication, protected default, and verified review evidence were retained. The disposable services were drained and removed. Docker reported zero remaining containers or networks for the deployment.
