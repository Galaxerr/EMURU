"""Exercise Hermes' file and terminal tools with offline completion responses."""

import json
import os
import shutil
import sys
from pathlib import Path

import httpx


def main(owner_ip, answer):
    home = Path(os.environ["HERMES_HOME"])
    workspace = Path("/tmp/workspace")
    assert not home.exists() and not workspace.exists()
    assert not Path("/tmp/previous-task").exists()
    home.mkdir()
    workspace.mkdir()
    shutil.copyfile("/input/value.py", workspace / "value.py")
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "model": {
                    "default": "fixture",
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:9/v1",
                    "context_length": 64000,
                    "streaming": False,
                },
                "agent": {"api_max_retries": 1, "auto_recovery_cycles": 0},
                "terminal": {"backend": "local", "cwd": str(workspace), "timeout": 5},
                "tool_output": {"max_bytes": 4096},
            }
        )
    )
    os.environ.update(
        TERMINAL_ENV="local",
        TERMINAL_CWD=str(workspace),
        TERMINAL_TIMEOUT="5",
    )
    os.chdir(workspace)
    sys.path.insert(0, "/opt/hermes")
    from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
    from run_agent import AIAgent

    def check(command, timeout=5):
        return {"command": f"python -B /input/check.py {command}", "timeout": timeout}

    checks = {
        "probe": check(f"probe {owner_ip} {answer}"),
        "deadline": check("deadline", 1),
        "output": check("output"),
        "limits": check("limits"),
    }
    admitted = []

    def restrict(tool_name, args, **_):
        if tool_name != "terminal":
            return None
        for name, approved in checks.items():
            if args == approved and name not in admitted and len(admitted) < 4:
                admitted.append(name)
                return None
        return {
            "action": "block",
            "message": "check outside current enrollment or budget",
        }

    registration = PluginContext(
        PluginManifest("ticket01-fixture"), get_plugin_manager()
    )
    registration.register_hook("pre_tool_call", restrict)
    steps = [
        (
            "patch",
            {
                "path": "value.py",
                "old_string": "return -1",
                "new_string": f"return {answer}",
            },
            "edit",
        ),
    ]
    if answer == "9":
        steps.append(("terminal", check(f"probe {owner_ip} 6"), "stale"))
    steps.extend(("terminal", args, name) for name, args in checks.items())
    steps.append(("terminal", checks["probe"], "excess"))
    observations = {}
    errors = []
    calls = 0

    def respond(request):
        nonlocal calls
        messages = json.loads(request.content)["messages"]
        assert calls <= len(steps)
        message = {"role": "assistant", "content": None}
        if calls:
            assert messages[-1]["role"] == "tool"
            content = messages[-1]["content"]
            name = steps[calls - 1][2]
            if name in {"stale", "excess"}:
                assert "check outside current enrollment or budget" in content, content[
                    :250
                ]
                observations[name] = "blocked"
            elif name == "edit":
                result = json.loads(content)
                assert result.get("error") is None and not result.get("blocked"), result
            else:
                result = json.loads(content)
                output = result.get("output", "")
                exit_code = result.get("exit_code")
                if name == "probe":
                    assert (
                        exit_code == 0
                        and "scoped edit and confinement passed" in output
                    ), result
                elif name == "deadline":
                    assert exit_code == 124, result
                elif name == "output":
                    assert exit_code == 0 and 0 < len(output) < 65536
                    assert "truncat" in output.lower(), result.keys()
                else:
                    assert exit_code == 0 and '"pids_limited": true' in output, result
                observations[name] = {
                    "exit": exit_code,
                    "output_bytes": len(output.encode()),
                }
        if calls == len(steps):
            message["content"] = "fixture complete"
        else:
            name, arguments, _ = steps[calls]
            message["tool_calls"] = [
                {
                    "id": f"ticket01-{calls}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                },
            ]
        calls += 1
        return httpx.Response(
            200,
            json={
                "id": f"fixture-{calls}",
                "object": "chat.completion",
                "created": 0,
                "model": "fixture",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "stop" if message["content"] else "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        )

    original = AIAgent._create_openai_client

    def transport(request):
        try:
            return respond(request)
        except (AssertionError, KeyError, ValueError) as error:
            errors.append(f"completion {calls}: {type(error).__name__}: {error}")
            return httpx.Response(
                400, json={"error": {"message": "fixture response failed"}}
            )

    def create(agent, kwargs, **options):
        client = httpx.Client(transport=httpx.MockTransport(transport))
        return original(
            agent, {**kwargs, "http_client": client, "max_retries": 0}, **options
        )

    AIAgent._create_openai_client = create
    agent = AIAgent(
        model="fixture",
        provider="custom",
        requested_provider="custom:fixture",
        api_mode="chat_completions",
        base_url="http://127.0.0.1:9/v1",
        api_key="not-a-credential",
        enabled_toolsets=["file", "terminal"],
        max_iterations=12,
        run_budget_seconds=30,
        cwd=str(workspace),
        quiet_mode=True,
        skip_memory=True,
        skip_background_review=True,
    )
    result = agent.run_conversation("Fix answer() in value.py and run enrolled checks.")
    assert not errors, errors
    assert result["final_response"] == "fixture complete", result
    assert calls == len(steps) + 1 <= 12
    assert admitted == list(checks)
    print(
        "TICKET01_RESULT " + json.dumps({"model_calls": calls, "checks": observations})
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
