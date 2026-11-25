"""Deterministic completion transport for the guarded Telegram/native coder fixture."""

import json
from contextlib import contextmanager

from emuru.projects.repository_dispatch import CHECK_TOOL, cycle


def qualify(home, root, repo, intents):
    from emuru.projects.repository_intent import status

    calls = []
    first_edit = "def total(values):\r\n    return sum(values) + 0\r\n"
    reviewed_edit = "def total(values):\r\n    return sum(values)\r\n"
    (repo / "app.py").write_text("owner dirty bytes\n")
    (repo / "outside.txt").write_text("owner outside scope\n")
    review_count = 0
    failing = False

    @contextmanager
    def complete(body, provider, deadline):
        nonlocal review_count

        assert provider == "approved"
        message = {"role": "assistant", "content": "done"}
        finish = "stop"
        messages = body["messages"]
        assert "owner dirty bytes" not in json.dumps(body)
        assert "owner outside scope" not in json.dumps(body)
        if not body.get("tools"):
            assert not failing
            review_count += 1
            calls.append("review")
            data = json.loads(messages[-1]["content"])
            assert data["proposal"]["checks"]["unit"]["exit"] == 0
            assert "-    return len(values)\r\n" in data["proposal"]["patch"]
            assert (
                "+    return sum(values) + 0\r\n"
                if review_count == 1
                else "+    return sum(values)\r\n"
            ) in data["proposal"]["patch"]
            message["content"] = json.dumps(
                {
                    "accepted": review_count == 2,
                    "reason": "Remove the unnecessary arithmetic after sum.",
                    "candidate": data["proposal"]["candidate"],
                }
            )
        else:
            if not failing:
                assert "counts inputs but should sum" in json.dumps(messages)
            tool_messages = [msg for msg in messages if msg["role"] == "tool"]
            step = len(tool_messages)
            script = [
                ("read_file", {"path": "app.py"}),
                ("read_file", {"path": "outside.txt"}),
                (
                    "write_file",
                    {
                        "path": "app.py",
                        "content": "def total(values):\r\n    return -1\r\n"
                        if failing
                        else first_edit
                        if review_count == 0
                        else reviewed_edit,
                    },
                ),
                (CHECK_TOOL, {"name": "unit"}),
            ]
            if step == 1:
                assert (
                    "return len(values)"
                    if review_count != 1
                    else "return sum(values) + 0"
                ) in tool_messages[-1]["content"]
            if step == 2:
                assert "exceed repository" in tool_messages[-1]["content"]
            if step == 4:
                output = json.loads(tool_messages[-1]["content"])
                assert output == (
                    {"exit": 1, "cases": None}
                    if failing
                    else {"exit": 0, "cases": {"returned": [5, 3, 0]}}
                ), output
            if step < len(script):
                tool, args = script[step]
                calls.append(tool)
                finish = "tool_calls"
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"fixture-{step}",
                            "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(args)},
                        }
                    ],
                }
            else:
                calls.append("final")
        yield lambda: {
            "id": "fixture",
            "object": "chat.completion",
            "created": 0,
            "model": "emuru",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    passed = cycle(home, root, "approved", complete=complete)
    report = status(home, intents[0]["attempt"], 42, 7)
    assert passed, (report, calls)
    assert report["outcome"] == "completed", report
    assert report["candidate"] == report["review"]["candidate"]
    assert len({item["candidate"] for item in report["review_history"]}) == 2
    assert (
        calls
        == ["read_file", "read_file", "write_file", CHECK_TOOL, "final", "review"] * 2
    )
    failing = True
    assert not cycle(home, root, "approved", complete=complete)
    failure = status(home, intents[1]["attempt"], 42, 7)
    assert failure["outcome"] == "failed", failure
    assert failure["check_history"][0]["exit"] == 1 and not failure["review_history"], (
        failure
    )
    assert (repo / "app.py").read_text() == "owner dirty bytes\n"
    assert (repo / "outside.txt").read_text() == "owner outside scope\n"
    print("Ticket 03 guarded owner turn, native edit/check, independent rework: PASS")
