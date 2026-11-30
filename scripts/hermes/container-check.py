"""Disposable v0.5.0 acceptance: no live bot, credentials, cloud calls or weight pulls."""

import argparse
import hashlib
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DEPLOYMENT_SCRIPT = Path(__file__).with_name("container.py")


def subprocess_detail(error):
    output = (error.stderr or error.stdout or "").strip()
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return "\n".join(lines[-3:])


def fixture_secrets(config):
    # Bind daemon-side files directly: act's Compose client cannot stat host paths.
    secrets = config.pop("secrets", {})
    for service in config["services"].values():
        for secret in service.pop("secrets", []):
            name = secret if isinstance(secret, str) else secret["source"]
            target = name if isinstance(secret, str) else secret.get("target", name)
            service.setdefault("volumes", []).append(
                {
                    "type": "bind",
                    "source": secrets[name]["file"],
                    "target": str(Path("/run/secrets") / target),
                    "read_only": True,
                    "bind": {"create_host_path": False},
                }
            )


def docker_workspace(root):
    if os.environ.get("ACT") != "true":
        return root
    # Host networking shares hostnames; Docker's hostname mount identifies the runner.
    fields = (
        line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()
    )
    container = next(
        (Path(parts[3]).parent.name for parts in fields if parts[4] == "/etc/hostname"),
        "",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise RuntimeError("Cannot identify act runner from its Docker hostname mount")
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{json .Mounts}}", container],
        check=True,
        capture_output=True,
        text=True,
    )
    mounts = sorted(
        json.loads(result.stdout),
        key=lambda mount: len(mount["Destination"]),
        reverse=True,
    )
    for mount in mounts:
        destination = Path(mount["Destination"])
        if root.is_relative_to(destination):
            return Path(mount["Source"]) / root.relative_to(destination)
    raise RuntimeError("act workspace is not backed by a Docker mount")


def fixture():
    class Handler(BaseHTTPRequestHandler):
        attempts = 0

        def log_message(self, *args):
            pass

        def reply(self, data, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            self.reply({"attempts": Handler.attempts})

        def do_POST(self):
            assert self.headers.get("Authorization") == "Bearer synthetic-ollama-key"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/api/chat":
                return self.reply({"error": "native chat required"}, 400)
            Handler.attempts += 1
            assert body["model"] == "synthetic-cloud"
            assert body.get("stream") is True
            messages = body["messages"]
            if messages[-1].get("content") == "fail":
                return self.reply({"error": "synthetic unavailable"}, 503)
            message = {"role": "assistant", "content": ""}
            if any(item["role"] == "tool" for item in messages):
                assert any(
                    "SYNTHETIC_TOOL_OK" in item.get("content", "")
                    for item in messages
                    if item["role"] == "tool"
                )
                message["content"] = "SYNTHETIC_TOOL_OK"
            else:
                assert body["tools"][0]["function"]["name"] == "connection_probe"
                message["tool_calls"] = [
                    {
                        "id": "call_synthetic_1",
                        "type": "function",
                        "function": {
                            "name": "connection_probe",
                            "arguments": {"message": "ping"},
                        },
                    }
                ]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            self.wfile.write(
                (
                    json.dumps(
                        {
                            "model": body["model"],
                            "message": message,
                            "done": False,
                        }
                    )
                    + "\n"
                ).encode()
            )
            self.wfile.write(
                (
                    json.dumps(
                        {
                            "model": body["model"],
                            "message": {"role": "assistant", "content": ""},
                            "done": True,
                            "done_reason": "stop",
                            "prompt_eval_count": 1,
                            "eval_count": 1,
                        }
                    )
                    + "\n"
                ).encode()
            )

    ThreadingHTTPServer(("0.0.0.0", 11434), Handler).serve_forever()


def seed():
    import yaml

    from emuru.hermes import profile
    from emuru.telegram.queue import TelegramQueue, load_telegram_settings

    root = Path("/opt/emuru")
    home = profile.profile_home()
    from emuru.models.gateway import write_private
    from emuru.vault import mutations

    vault = Path("/state/vault")
    write_private(
        home / "vault-target.json",
        json.dumps({"mode": "real", "vault_path": str(vault)}),
    )
    (vault / "10_Projects").mkdir(mode=0o700, exist_ok=True)
    write_private(
        home / "mutation-policy.json",
        json.dumps(
            {"enabled": True, "roots": ["10_Projects"], "vault_path": str(vault)}
        ),
    )
    config = {"model": {}, "mcp_servers": {}}

    def set_value(key, value, force=False):
        cursor = config
        parts = key.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value

    profile.configure_profile(root, profile.config_getter(config), set_value)
    (home / "config.yaml").write_text(yaml.safe_dump(config))
    shutil.copyfile(root / "agents/emuru/SOUL.md", home / "SOUL.md")
    (home / "synthetic-history.json").write_text('{"synthetic_history": true}\n')
    queue = TelegramQueue(
        home / "emuru-telegram/queue.sqlite3",
        load_telegram_settings(root / "infra/hermes/telegram-settings.json"),
        42,
        clock=lambda: 100000,
    )
    try:
        update = {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 100000,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False},
                "text": "disposable persistence check",
            },
        }
        updates = [{**update, "update_id": uid} for uid in (1, 2, 3)]
        assert queue.stage(7, updates) == ["queued"] * 3
        completed = queue.claim(7)
        queue.finish(completed["sequence"], True)
        queue.claim(7)
        queue.mark_tools_started(7, 2)
        assert queue.status() == {"completed": 1, "started": 1, "queued": 1}
        request, repeated = mutations.begin_request(
            home, vault, 42, 7, 2, "disposable persistence check"
        )
        assert not repeated
        mutations.activate_request(home, request, queue.path, 7, 2)
        assert mutations.authenticated_request(home, vault) == request
        proposal = mutations.propose_note(
            home,
            vault,
            "10_Projects/persisted.md",
            content="# Persisted owner effect\n",
            authenticated_id=request,
        )
        mutations.record_preview(
            home, proposal["proposal_id"], proposal["approval_digest"], complete=True
        )
        assert (
            mutations.apply_proposal(
                home,
                vault,
                proposal["proposal_id"],
                proposal["approval_digest"],
                writers_paused=True,
                owner=42,
                bot=7,
                application_request=request,
            )["outcome"]
            == "applied"
        )
        mutations.finish_request(home, request)
        # Model a stopped process with publication durable but its final receipt uncertain.
        with mutations.journal(home) as db:
            db.execute(
                "UPDATE receipts SET outcome='prepared' WHERE proposal_id=?",
                (proposal["proposal_id"],),
            )
            db.commit()
    finally:
        queue.close()


def snapshot():
    from emuru.hermes import profile

    home = profile.profile_home()
    database = home / "emuru-telegram/queue.sqlite3"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute("SELECT * FROM updates ORDER BY sequence").fetchall()
    assert len(rows) == 3
    payload = {
        "receipts": rows,
        "mutation_tables": {},
        "files": {
            name: hashlib.sha256((home / name).read_bytes()).hexdigest()
            for name in ("synthetic-history.json", "config.yaml", "SOUL.md")
        },
        "route": hashlib.sha256(
            Path(os.environ["EMURU_CONTAINER_ROUTE"]).read_bytes()
        ).hexdigest(),
    }
    from emuru.vault.mutations import journal

    with journal(home) as db:
        for table in (
            "owner_requests",
            "request_updates",
            "proposal_bindings",
            "preview_deliveries",
            "application_requests",
            "proposals",
            "receipts",
            "validated_proposals",
            "proposal_edits",
            "proposal_requests",
            "proposal_lifecycle",
            "revision_requests",
            "intents",
        ):
            payload["mutation_tables"][table] = db.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    print(digest)
    return digest


def profile_lifecycle():
    from hermes_cli.config import read_user_config_raw, save_config

    from emuru.hermes import profile

    root = Path("/opt/emuru")
    home = profile.profile_home()
    config = read_user_config_raw()

    def set_value(key, value, force=False):
        cursor = config
        parts = key.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
        save_config(config)

    profile.configure_profile(root, profile.config_getter(config), set_value)
    print("Profile apply: PASS", flush=True)
    first = snapshot()
    assert snapshot() == first
    print(
        "Profile/history, route and completed/uncertain/pending receipts survive application recreation: PASS",
        flush=True,
    )
    from emuru.vault import mutations

    vault = Path(json.loads((home / "vault-target.json").read_text())["vault_path"])
    request, repeated = mutations.begin_request(
        home, vault, 42, 7, 4, "disposable persistence check"
    )
    assert repeated
    preview = mutations.request_previews(home, request)[0]
    assert preview["outcome"] == "prepared"
    note = vault / preview["path"]
    before = note.read_bytes(), note.stat().st_mtime_ns
    subprocess.run(
        [
            str(root / ".venv/bin/python"),
            str(root / "scripts/hermes/vault.py"),
            "mutation-recover",
            "--profile-home",
            str(home),
            "--vault",
            str(vault),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    assert mutations.request_previews(home, request)[0]["outcome"] == "applied"
    assert (note.read_bytes(), note.stat().st_mtime_ns) == before
    print(
        "Owner requests / previews / uncertain publication survive recreation without replay: PASS",
        flush=True,
    )
    subprocess.run(["scripts/hermes/telegram.sh", "--status"], check=True)
    print("Telegram status: PASS", flush=True)


def native_inference():
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from openai import OpenAI

    runtime = resolve_runtime_provider(requested="custom:emuru", target_model="emuru")
    assert runtime["base_url"] == "http://litellm:4000/v1"
    assert runtime["api_key"] == os.environ["EMURU_GATEWAY_KEY"]
    client = OpenAI(
        base_url=runtime["base_url"], api_key=runtime["api_key"], max_retries=0
    )
    messages = [{"role": "user", "content": "probe"}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "connection_probe",
                "parameters": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            },
        }
    ]
    first = client.chat.completions.create(
        model="emuru", messages=messages, tools=tools
    )
    message = first.choices[0].message
    assert len(message.tool_calls) == 1
    call = message.tool_calls[0]
    assert call.id and call.function.name == "connection_probe"
    assert json.loads(call.function.arguments) == {"message": "ping"}
    messages += [
        message.model_dump(exclude_none=True),
        {"role": "tool", "tool_call_id": call.id, "content": "SYNTHETIC_TOOL_OK"},
    ]
    second = client.chat.completions.create(
        model="emuru", messages=messages, tools=tools
    )
    assert second.choices[0].message.content == "SYNTHETIC_TOOL_OK"
    print("Pinned Hermes provider / native tool round trip: PASS")


def verify(config_only=False):
    if not __debug__ and not config_only:
        raise SystemExit("Qualification requires Python assertions enabled.")
    import yaml

    from emuru.models.gateway import render, write_private

    root = Path(__file__).resolve().parents[2]
    image = os.environ.get("EMURU_TEST_IMAGE", "emuru:latest")
    # Keep disposable state in the workspace mount for daemon path translation.
    runtime = root / ".runtime"
    runtime.mkdir(mode=0o700, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix="emuru-container-", dir=runtime))
    os.umask(0o077)
    vault = private / "vault"
    (vault / "00_Inbox").mkdir(parents=True, mode=0o700)
    (vault / ".git").mkdir(mode=0o700)
    deployment = runpy.run_path(str(DEPLOYMENT_SCRIPT))
    values = deployment["prepare_deployment"](private, vault, 42)
    key = "sk-" + os.urandom(24).hex()
    write_private(values["EMURU_GATEWAY_KEY_FILE"], key)
    for name in deployment["UPSTREAM_KEYS"].values():
        value = "synthetic-ollama-key" if name == "OLLAMA_API_KEY" else ""
        write_private(values[f"EMURU_{name}_FILE"], value)
    route = {
        "schema_version": 1,
        "primary": {"provider": "ollama", "model": "synthetic-cloud"},
        "fallback": {
            "provider": "ollama",
            "model": "synthetic-local",
            "digest": "a" * 64,
            "context_tokens": 65536,
            "output_reserve_tokens": 4096,
            "qualification": None,
        },
    }
    write_private(values["EMURU_ROUTE"], json.dumps(route))
    config = yaml.safe_load(render(route))
    write_private(
        values["EMURU_GATEWAY_CONFIG"], yaml.safe_dump(config, sort_keys=True)
    )
    write_private(
        private / "deployment.env",
        "".join(f"{key}={value}\n" for key, value in values.items()),
    )
    command = [
        "docker",
        "compose",
        "--project-name",
        private.name,
        "--env-file",
        str(private / "deployment.env"),
        "-f",
        str(root / "infra/docker/compose.yaml"),
    ]

    def compose(*args, extra=()):
        result = subprocess.run(
            [*command, *extra, *args], check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    compose("config", "--quiet")
    print("Compose private-path configuration: PASS", flush=True)
    if config_only:
        shutil.rmtree(private)
        return
    daemon_root = docker_workspace(root)

    def daemon_path(path):
        return str(daemon_root / Path(path).relative_to(root))

    if daemon_root != root:
        config = json.loads(compose("--profile", "agent", "config", "--format", "json"))
        fixture_secrets(config)
        for service in config["services"].values():
            for volume in service.get("volumes", []):
                if volume["type"] == "bind" and volume["source"] != "/dev/null":
                    volume["source"] = daemon_path(volume["source"])
        write_private(private / "compose.json", json.dumps(config))
        command[-1] = str(private / "compose.json")
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            daemon_path(root / "src") + ":/work/src:ro",
            "-v",
            daemon_path(root / "tests/gateway_proxy_fixture.py")
            + ":/work/tests/gateway_proxy_fixture.py:ro",
            "-e",
            "PYTHONPATH=/work/src",
            "--entrypoint",
            "python",
            yaml.safe_load((root / "infra/docker/compose.yaml").read_text())[
                "services"
            ]["litellm"]["image"],
            "/work/tests/gateway_proxy_fixture.py",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    print("Gateway proxy fixture: PASS", flush=True)
    mount = {
        "type": "bind",
        "source": daemon_path(Path(__file__).resolve()),
        "target": "/check.py",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    override = {
        "services": {
            "emuru": {
                "image": image,
                "volumes": [
                    mount,
                    *[
                        {
                            "type": "bind",
                            "source": daemon_path(root / path),
                            "target": "/opt/emuru/" + path,
                            "read_only": True,
                            "bind": {"create_host_path": False},
                        }
                        for path in ("src", "infra/hermes", "tests", "scripts/hermes")
                    ],
                ],
            },
            "litellm": {
                "ports": ["127.0.0.1::4000"],
                "healthcheck": {"interval": "1s", "retries": 120},
            },
            "ollama": {"healthcheck": {"interval": "1s", "retries": 120}},
        }
    }
    write_private(private / "check.yaml", yaml.safe_dump(override))
    extra = ("-f", str(private / "check.yaml"))

    def app(*args):
        # Keep transient uv interpreter caches out of shared persistent state.
        return compose(
            "run",
            "--rm",
            "--no-deps",
            "--env",
            "UV_NO_CACHE=1",
            "emuru",
            *args,
            extra=extra,
        )

    def run_app_check(label, *args):
        try:
            app(*args)
        except subprocess.CalledProcessError as error:
            detail = subprocess_detail(error)
            return label, detail or f"command exited with status {error.returncode}"
        except (OSError, RuntimeError, ValueError) as error:
            return label, f"{type(error).__name__}: {error}"
        return label, None

    try:
        compose(
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "180",
            "--pull",
            "never",
            "--no-build",
            "ollama",
            "litellm",
            extra=extra,
        )
        before = compose("exec", "-T", "ollama", "ollama", "list")
        cache_identity = compose(
            "exec", "-T", "ollama", "sha256sum", "/root/.ollama/id_ed25519.pub"
        )
        compose(
            "up",
            "-d",
            "--wait",
            "--force-recreate",
            "--pull",
            "never",
            "--no-build",
            "ollama",
            "litellm",
            extra=extra,
        )
        assert compose("exec", "-T", "ollama", "ollama", "list") == before
        assert (
            compose("exec", "-T", "ollama", "sha256sum", "/root/.ollama/id_ed25519.pub")
            == cache_identity
        )
        print(
            "Ollama cache identity recreation: PASS (empty disposable inventory; model-digest persistence pending)",
            flush=True,
        )
        checks = (
            (
                "Synthetic vault prepare",
                "uv",
                "run",
                "--frozen",
                "--no-sync",
                "python",
                "scripts/hermes/vault.py",
                "prepare",
            ),
            (
                "Synthetic vault check",
                "uv",
                "run",
                "--frozen",
                "--no-sync",
                "python",
                "scripts/hermes/vault.py",
                "check",
            ),
            (
                "Owner-bound mutation acceptance",
                "/opt/emuru/.venv/bin/python",
                "-m",
                "pytest",
                "-q",
                "tests/vault/test_vault_apply.py",
                "tests/vault/test_vault_proposal_mcp.py",
                "tests/projects/test_proposal_lifecycle.py",
                "tests/vault/test_vault_recovery.py",
                "tests/telegram/test_telegram_runtime.py",
            ),
            (
                "Telegram runtime check",
                "scripts/hermes/telegram.sh",
                "--runtime-check",
            ),
            (
                "Vault profile offline check",
                "uv",
                "run",
                "--frozen",
                "--no-sync",
                "python",
                "scripts/hermes/vault-profile.py",
                "--offline",
            ),
            (
                "Telegram offline check",
                "scripts/hermes/telegram.sh",
                "--offline",
            ),
        )
        with ThreadPoolExecutor(max_workers=len(checks)) as executor:
            results = list(
                executor.map(
                    lambda check: run_app_check(check[0], *check[1:]),
                    checks,
                )
            )
        failures = []
        for label, error in results:
            if error:
                print(f"{label}: ERROR: {error}", file=sys.stderr, flush=True)
                failures.append(label)
            else:
                print(f"{label}: PASS", flush=True)
        if failures:
            raise RuntimeError("failed checks: " + ", ".join(failures))
        app("/opt/emuru/.venv/bin/python", "/check.py", "seed")
        print("Profile seed: PASS", flush=True)
        app(
            "/opt/hermes/.venv/bin/python",
            "/opt/emuru/tests/native_inference_case.py",
        )
        print("Pinned Hermes native inference: PASS", flush=True)
        print(
            app(
                "/opt/hermes/.venv/bin/python",
                "/opt/emuru/tests/project_board_case.py",
                "seed",
                "/state/project-board-acceptance",
            ),
            flush=True,
        )
        print(
            app(
                "/opt/hermes/.venv/bin/python",
                "/opt/emuru/tests/scout_board_case.py",
                "seed",
                "/state/scout-board-acceptance",
            ),
            flush=True,
        )
        print(
            app(
                "/opt/emuru/.venv/bin/python",
                "/opt/emuru/tests/telegram_shutdown_fixture.py",
            ),
            flush=True,
        )
        print(
            app("/opt/hermes/.venv/bin/python", "/check.py", "profile-lifecycle"),
            flush=True,
        )
        compose("stop", extra=extra)
        print(
            app(
                "/opt/hermes/.venv/bin/python",
                "/opt/emuru/tests/project_board_case.py",
                "reopen",
                "/state/project-board-acceptance",
            ),
            flush=True,
        )
        print(
            app(
                "/opt/hermes/.venv/bin/python",
                "/opt/emuru/tests/scout_board_case.py",
                "reopen",
                "/state/scout-board-acceptance",
            ),
            flush=True,
        )
        override["services"]["litellm"]["environment"] = {
            "EMURU_GATEWAY_TEST_FIXTURE": "1",
            "EMURU_TEST_PRIMARY_BASE": "http://ollama:11434",
        }
        override["services"]["ollama"] = {
            "image": image,
            "entrypoint": ["/usr/local/bin/python", "/check.py", "fixture"],
            "volumes": [mount],
            "healthcheck": {
                "test": [
                    "CMD",
                    "python",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://localhost:11434/stats')",
                ],
                "interval": "1s",
                "retries": 120,
            },
        }
        write_private(private / "check.yaml", yaml.safe_dump(override))
        compose(
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "180",
            "--pull",
            "never",
            "--no-build",
            "ollama",
            "litellm",
            extra=extra,
        )
        address = "http://" + compose("port", "litellm", "4000", extra=extra)
        compose(
            "run",
            "--rm",
            "--no-deps",
            "litellm",
            "python",
            "-m",
            "emuru.models.startup",
            extra=extra,
        )
        print(
            "Selected primary / authenticated gateway startup probe: PASS", flush=True
        )

        def attempts():
            return json.loads(
                compose(
                    "exec",
                    "-T",
                    "ollama",
                    "python",
                    "-c",
                    "import urllib.request; print(urllib.request.urlopen('http://localhost:11434/stats').read().decode())",
                    extra=extra,
                )
            )["attempts"]

        assert attempts() == 2

        def request(token, model="emuru", content="fail"):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            try:
                with urlopen(
                    Request(
                        address + "/v1/chat/completions",
                        json.dumps(
                            {
                                "model": model,
                                "messages": [{"role": "user", "content": content}],
                            }
                        ).encode(),
                        headers,
                    ),
                    timeout=30,
                ) as response:
                    return response.status
            except HTTPError as error:
                return error.code

        assert request(None) in (401, 403)
        # This pinned DB-free proxy rejects non-master keys with HTTP 400 (no_db_connection).
        assert request("sk-wrong") in (400, 401, 403)
        assert request(key, model="unknown") in (400, 404)
        assert attempts() == 2
        print(app("/opt/hermes/.venv/bin/python", "/check.py", "native"), flush=True)
        assert attempts() == 4
        assert request(key) >= 400
        assert attempts() == 5
        assert key not in compose("logs", "--no-color", extra=extra)
        print(
            "Gateway auth / alias rejection / one attempt per request / secret-free logs: PASS",
            flush=True,
        )
        # Exercise the operator interfaces against this disposable project only.
        lifecycle = deployment["status"].__globals__
        lifecycle["DEPLOYMENT_ENV"] = private / "deployment.env"
        lifecycle["PROJECT_NAME"] = private.name
        lifecycle["docker_compose"] = lambda *args: compose(*args, extra=extra)
        report = deployment["status"](private)
        assert report["state"] == "UNAVAILABLE", report
        assert report["last_used"] and report["last_used"]["route"] == "primary", report
        override["services"]["emuru"]["command"] = [
            "/opt/emuru/.venv/bin/python",
            "/opt/emuru/tests/telegram_shutdown_fixture.py",
            "--child",
            "/state/shutdown-check",
            "timeout",
        ]
        write_private(private / "check.yaml", yaml.safe_dump(override))
        compose(
            "--profile",
            "agent",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "emuru",
            extra=extra,
        )
        for _ in range(50):
            if "TURN_STARTED" in compose("logs", "--no-color", "emuru", extra=extra):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Synthetic worker did not start")
        report = deployment["status"](private)
        assert report["state"] == "UNKNOWN", (
            report
        )  # Process health is not guarded readiness.
        assert report["last_used"]["route"] == "primary"
        for _ in range(2):
            deployment["sleep"](private)
            assert deployment["status"](private)["state"] == "STOPPED"
        from emuru.telegram.queue import diagnostics

        assert diagnostics(private / "state/shutdown-check/queue.sqlite3")["queue"] == {
            "interrupted": 1,
            "queued": 1,
        }
        print(
            "Docker status / ordered repeated sleep / interrupted receipts: PASS",
            flush=True,
        )
        override["services"]["emuru"]["command"][-2] = "/state/forced-check"
        write_private(private / "check.yaml", yaml.safe_dump(override))
        compose(
            "--profile",
            "agent",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--force-recreate",
            "emuru",
            extra=extra,
        )
        for _ in range(50):
            if "TURN_STARTED" in compose("logs", "--no-color", "emuru", extra=extra):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Synthetic forced-stop worker did not start")
        compose("kill", "--signal", "SIGKILL", "emuru", extra=extra)
        forced = private / "state/forced-check/queue.sqlite3"
        assert diagnostics(forced)["queue"] == {"started": 1, "queued": 1}
        from emuru.telegram.queue import TelegramQueue, load_telegram_settings

        queue = TelegramQueue(
            forced,
            load_telegram_settings(root / "infra/hermes/telegram-settings.json"),
            42,
            clock=lambda: 100000,
        )
        try:
            queue.recover()
            assert queue.status() == {"interrupted": 1, "queued": 1}
            assert "Some actions may already have completed" in queue.terminal_notice(
                7, 1
            )
            assert queue.claim(7)["update_id"] == 2
            assert queue.claim(7) is None
        finally:
            queue.close()
        deployment["sleep"](private)
        assert deployment["status"](private)["state"] == "STOPPED"
        print(
            "Docker forced termination / recreation / uncertain no-replay recovery: PASS",
            flush=True,
        )
    finally:
        compose("down", "--remove-orphans", extra=extra)
        print("Disposable containers stopped: PASS", flush=True)


def acceptance(config_only=False):
    started = time.monotonic()
    verify(config_only)
    if config_only:
        return
    print(f"Container contracts: {time.monotonic() - started:.1f}s", flush=True)
    started = time.monotonic()
    runpy.run_path(str(Path(__file__).with_name("wake-check.py")))["verify"](
        native_checked=True
    )
    print(f"Wake/update/rollback: {time.monotonic() - started:.1f}s", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        nargs="?",
        choices=(
            "verify",
            "fixture",
            "seed",
            "snapshot",
            "native",
            "profile-lifecycle",
        ),
        default="verify",
    )
    parser.add_argument("--config-only", action="store_true")
    args = parser.parse_args()
    if not __debug__ and (args.mode != "verify" or not args.config_only):
        raise SystemExit("Qualification requires Python assertions enabled.")
    if Path("/opt/emuru/src").is_dir():
        sys.path.insert(0, "/opt/emuru/src")
    try:
        {
            "verify": lambda: acceptance(args.config_only),
            "fixture": fixture,
            "seed": seed,
            "snapshot": snapshot,
            "native": native_inference,
            "profile-lifecycle": profile_lifecycle,
        }[args.mode]()
    except subprocess.CalledProcessError as error:
        detail = subprocess_detail(error)
        print(
            f"ERROR: command exited with status {error.returncode}"
            + (f": {detail}" if detail else ""),
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    except AssertionError as error:
        print(
            f"ERROR: assertion failed{f': {error}' if error else ''}",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1)
