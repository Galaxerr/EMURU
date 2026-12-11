# Stage Telegram input before native dispatch

Stage an entire poll batch durably before native acknowledgement. If staging fails or the consumer stops, leave unstaged updates unacknowledged. Count every fetched update, including filtered inputs, status requests, and duplicates. Only the durable worker admits queued requests into native handlers, after readiness and outside native startup buffering. Prevent a second native text batch from joining the same durable turn. Native controls are new actions, but update IDs still guard against replay.

Normalize the raw Telegram boundary before producing trusted text. PTB serializes absent service flags as false even for plain text. Service, edit, media, reply, and forward metadata cannot establish prompt content or approval authority. Persist a bound command so reply metadata has no role after restart. Stored draft context stays outside the bounded authenticated envelope, and approval bindings survive terminal receipt pruning and cannot authorize a replacement generation.

Render the stored-proposal acknowledgement without tool invocation. Groq can otherwise parse acknowledgement text as a tool call when tools are enabled.

Retain native history recovery while closing durable work with an uncertain outcome. A recovered turn may already have written to the vault, so it cannot produce a second model turn or another failure notice. The worker owns failure notices and reserves delivery before an uncertain send. Closing the turn revokes inherited permission to send from detached tasks. An uncertain reply outcome blocks native formatting, thread, and network retry paths. Typing refresh cancellation has no such effect. Validate the effective PTB payload after its `api_kwargs` merge, use Telegram pre entities for literal backticks, and hold draft egress until the stored proposal outcome is known.

Contain SDK and provider errors before they cross operator or IPC boundaries. They may carry tokens, URLs, owner IDs, evidence, or request text. An acknowledgement failure cannot replay an admitted action, and a failure after admission closes cannot reopen it.
