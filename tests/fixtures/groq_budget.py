"""Disposable Ticket 06 inference profile. Native authorization and tools still own all effects."""

import json

import groq_pacing as pacing
import tiktoken
from litellm.llms.custom_llm import CustomLLMError

EDIT = (
    "In emuru-native-qualification-01, implement add_numbers(a,b) in add_numbers.py "
    "to return a+b. Run unit and publish on branch qual/ticket06."
)
NOTE = "Create a new project note named emuru-native-qualification-02"
NAME = "emuru-native-qualification-02.md"
RESOLVE = "emuru_resolve_repository"
PREPARE = "emuru_prepare_repository_change"
SEARCH = "mcp__vault__vault_search"
OPEN = "mcp__vault__vault_open"
PROPOSE = "mcp__vault__vault_propose"
TARGET = 6500
# shortcut: reserve for provider framing until Groq exposes exact preflight accounting.
FRAMING = 384


def refuse(reason):
    raise CustomLLMError(status_code=422, message=reason)


def encoded_tokens(value):
    return len(
        tiktoken.get_encoding("o200k_harmony").encode_ordinary(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        )
    )


def measure(messages, tools, completion):
    sizes = dict.fromkeys(("system", "user", "history", "results"), 0)
    current = max(
        (idx for idx, item in enumerate(messages) if item["role"] == "user"),
        default=-1,
    )
    for index, item in enumerate(messages):
        role = item["role"]
        category = (
            "system"
            if role in {"system", "developer"}
            else "results"
            if role == "tool"
            else "user"
            if index == current
            else "history"
        )
        sizes[category] += encoded_tokens(item)
    sizes["schemas"] = encoded_tokens(tools) if tools else 0
    sizes["completion"] = completion
    return sizes


def tool_result(message):
    content = message["content"]
    result = json.JSONDecoder().raw_decode(content[content.index("{") :])[0]
    return json.loads(result["result"]) if "result" in result else result


def paired_results(tail):
    results = {}
    if len(tail) % 2:
        refuse("Qualification continuation lacks its complete tool result")
    for call, reply in zip(tail[::2], tail[1::2], strict=True):
        items = call.get("tool_calls", [])
        if (
            call["role"] != "assistant"
            or reply["role"] != "tool"
            or len(items) != 1
            or items[0]["id"] != reply.get("tool_call_id")
        ):
            refuse("Qualification continuation has an unexpected tool result")
        name = items[0]["function"]["name"]
        if name in results:
            refuse("Qualification tool already executed in this turn")
        results[name] = tool_result(reply)
    return results


def step(intent, results):
    calls = tuple(results)
    if intent == EDIT:
        if not calls:
            return (
                RESOLVE,
                "Resolve the exact repository in this owner message using source current.",
                480,
            )
        if calls == (RESOLVE,) and results[RESOLVE].get("status") == "resolved":
            return (
                PREPARE,
                "Prepare the exact allowed create-and-check scope. Include README.md and add_numbers.py in read.",
                640,
            )
        if calls == (RESOLVE, PREPARE) and results[PREPARE].get("status") == "prepared":
            return (
                None,
                "Report that the repository plan awaits owner confirmation.",
                256,
            )
    else:
        if not calls:
            return (
                SEARCH,
                "Search for the exact project slug with limit 3 before creating a proposal.",
                480,
            )
        if calls[0] == SEARCH:
            search = results[SEARCH]
            if search.get("incomplete") is not False or "results" not in search:
                refuse("Project search did not establish complete results")
            paths = {row["path"] for row in search["results"]}
            if f"10_Projects/{NAME}" in paths:
                refuse("The requested project path already exists")
            if calls == (SEARCH,) and f"00_Inbox/{NAME}" in paths:
                return (
                    OPEN,
                    f"Open 00_Inbox/{NAME} with max_chars 800 to preserve its source link.",
                    480,
                )
            if calls == (SEARCH,) or (
                calls == (SEARCH, OPEN)
                and results[OPEN].get("path") == f"00_Inbox/{NAME}"
                and results[OPEN].get("truncated") is False
            ):
                return (
                    PROPOSE,
                    f"Propose a compact new note at 10_Projects/{NAME} using the project note format. Only supply path and content.",
                    850,
                )
            if calls in {(SEARCH, PROPOSE), (SEARCH, OPEN, PROPOSE)} and (
                results[PROPOSE].get("outcome") == "proposed"
                and results[PROPOSE].get("path") == f"10_Projects/{NAME}"
            ):
                return (
                    None,
                    "Report the stored proposal and that it awaits owner approval.",
                    256,
                )
    refuse("Qualification tool did not produce the required result")


def shape(messages, params):
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]["role"] == "user":
            break
    else:
        return messages, params, None
    intent = messages[index].get("content")
    if intent not in (EDIT, NOTE):
        return messages, params, None
    if any(item["role"] not in {"system", "developer"} for item in messages[:index]):
        refuse("Qualification request requires a fresh owner session")
    chosen, guidance, cap = step(intent, paired_results(messages[index + 1 :]))
    tools = [
        tool for tool in params.get("tools", []) if tool["function"]["name"] == chosen
    ]
    if len(tools) != int(chosen is not None):
        refuse("Qualification tool is unavailable")
    choice = {"type": "function", "function": {"name": chosen}} if chosen else "none"
    if params.get("tool_choice") == "none" and chosen:
        refuse("Qualification tool is blocked by native policy")
    system = messages[0]
    if system["role"] != "system" or not isinstance(system["content"], str):
        refuse("Qualification system prompt is unavailable")
    scoped = [
        {**system, "content": system["content"] + "\n\n" + guidance},
        *messages[1:],
    ]
    return (
        scoped,
        {**params, "tools": tools, "tool_choice": choice, "max_tokens": cap},
        chosen,
    )


class BudgetedGuard(pacing.PacedGuard):
    async def run(self, messages, optional_params, streaming=False):
        before = measure(
            messages,
            optional_params.get("tools") or [],
            optional_params.get("max_tokens"),
        )
        pacing.record(f"stage=native budget={before}")
        messages, params, chosen = shape(messages, optional_params)
        usage = measure(messages, params.get("tools") or [], 0)
        remaining = TARGET - FRAMING - sum(usage.values())
        if remaining < 256:
            refuse("Qualification input leaves insufficient output headroom")
        params = {
            **params,
            "max_tokens": min(params.get("max_tokens") or 512, remaining),
        }
        result = await super().run(messages, params, streaming)
        calls = result.choices[0].message.tool_calls or []
        if chosen and [call.function.name for call in calls] != [chosen]:
            refuse("Groq did not invoke the selected qualification tool")
        if result.usage:
            pacing.record(
                f"stage=provider prompt={result.usage.prompt_tokens} completion={result.usage.completion_tokens}"
            )
        return result

    async def observe(self, send, client, request, **kwargs):
        if request.method != "POST" or request.url != pacing.GROQ_CHAT:
            return await super().observe(send, client, request, **kwargs)
        payload = json.loads(request.content)
        cap = payload.get("max_completion_tokens") or payload.get("max_tokens")
        if type(cap) is not int or cap <= 0:
            refuse("Groq wire request lost its completion bound")
        usage = measure(payload["messages"], payload.get("tools") or [], cap)
        total = sum(usage.values()) + FRAMING
        pacing.record(f"stage=groq_wire budget={usage} estimated_with_framing={total}")
        if total > TARGET:
            refuse("Groq wire request exceeds qualification token budget")
        response = await super().observe(send, client, request, **kwargs)
        if response.status_code == 400:
            await response.aread()
            try:
                error = response.json().get("error", {})
                if error.get("code") == "tool_use_failed":
                    pacing.record(
                        f"stage=groq_error tool_use_failed=True generation_present={bool(error.get('failed_generation'))}"
                    )
            except (AttributeError, ValueError):
                pass
        return response


guard = pacing.guard = BudgetedGuard()
