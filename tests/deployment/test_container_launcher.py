import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from emuru.environment import read_env
from emuru.models import gateway

ROOT = Path(__file__).resolve().parents[2]


def test_container_initializer_creates_private_deployment(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    vault = tmp_path / "vault"
    (vault / "00_Inbox").mkdir(parents=True)
    (vault / ".git").mkdir()
    monkeypatch.setenv("EMURU_VAULT_PATH", str(vault))
    for name in (
        "OLLAMA_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "EMURU_GATEWAY_KEY",
        "EMURU_TELEGRAM_OWNER_ID",
        "EMURU_CONTAINER_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    route_source = tmp_path / "source-route.json"
    gateway.write_private(
        route_source,
        json.dumps(
            {
                "schema_version": 1,
                "primary": {"provider": "ollama", "model": "cloud"},
                "fallback": {
                    "provider": "ollama",
                    "model": "local",
                    "digest": "a" * 64,
                    "context_tokens": 65536,
                    "output_reserve_tokens": 4096,
                    "qualification": None,
                },
            }
        ),
    )
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    assert module["deployment_home"]() == Path.home() / ".local/state/emuru/container"
    docker_dir = tmp_path / "infra/docker"
    docker_dir.mkdir(parents=True, mode=0o755)
    docker_dir.chmod(0o755)
    monkeypatch.setitem(
        module["initialize"].__globals__,
        "DEPLOYMENT_ENV",
        docker_dir / "deployment.env",
    )
    home = tmp_path / "deployment"
    monkeypatch.setitem(module["initialize"].__globals__, "DEFAULT_HOME", home)
    env_path = module["initialize"](route_source=route_source, telegram_owner_id=42)
    assert env_path.name == "deployment.env"
    assert env_path.parent == docker_dir
    assert docker_dir.stat().st_mode & 0o777 == 0o755
    assert not (tmp_path / "deployment/deployment.env").exists()
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert (home / "profiles/emuru/config.yaml").read_text() == (
        "model: {}\nmcp_servers: {}\n"
    )
    assert json.loads((home / "profiles/emuru/vault-target.json").read_text()) == {
        "mode": "real",
        "vault_path": "/state/vault",
    }
    assert (home / "gateway.key").read_text().startswith("sk-")
    assert (home / "ollama-api.key").read_text().strip() == ""
    assert (home / "gemini-api.key").read_text().strip() == ""
    assert (home / "openai-api.key").read_text().strip() == ""
    assert gateway.read_route(home / "route.json")["primary"]["model"] == "cloud"
    assert "EMURU_UID=" in env_path.read_text()
    assert "EMURU_TELEGRAM_OWNER_ID=42" in env_path.read_text()
    assert f"EMURU_VAULT={vault}" in env_path.read_text()
    globals_ = module["initialize"].__globals__
    monkeypatch.setitem(globals_, "ROOT", tmp_path)
    (tmp_path / ".env").write_text(f"EMURU_VAULT_PATH={vault}\n")
    (tmp_path / ".env").chmod(0o600)
    monkeypatch.setattr(os, "environ", {})
    commands = []

    def run(command, check):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module["subprocess"], "run", run)
    module["compose"](home, "config", "--quiet")
    assert len(commands) == 1
    assert commands[0][-2:] == ["config", "--quiet"]
    assert all(command[-2:] != ["build", "emuru"] for command in commands)
    assert all(
        command[command.index("--env-file") + 1] == str(env_path)
        for command in commands
    )
    assert not (home / "deployment.env").exists()
    assert "EMURU_GATEWAY_KEY_FILE=" in env_path.read_text()
    assert "EMURU_OLLAMA_API_KEY_FILE=" in env_path.read_text()
    assert "EMURU_GEMINI_API_KEY_FILE=" in env_path.read_text()
    assert "EMURU_OPENAI_API_KEY_FILE=" in env_path.read_text()
    assert (home / "litellm.yaml").stat().st_mode & 0o777 == 0o600
    history = home / "profiles/emuru/history.txt"
    history.write_text("saved conversation")
    gateway_key = (home / "gateway.key").read_text()
    before = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (env_path, *home.rglob("*"))
        if path.is_file()
    }
    assert module["initialize"](home) == env_path
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before
    } == before
    assert history.read_text() == "saved conversation"
    assert (home / "gateway.key").read_text() == gateway_key
    assert "EMURU_TELEGRAM_OWNER_ID=42" in env_path.read_text()
    gateway.write_private(home / "route.json", "{}")
    with pytest.raises(ValueError, match="Invalid route shape"):
        module["saved_deployment"](home)
    assert len(commands) == 1


def test_wake_checks_saved_state_and_never_starts_while_systemd_active(
    tmp_path, monkeypatch
):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    home = tmp_path / "deployment"
    home.mkdir(mode=0o700)
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda requested: {"EMURU_PROFILE": str(home / "profiles/emuru")},
    )
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="active\n")

    monkeypatch.setattr(module["subprocess"], "run", run)
    with pytest.raises(ValueError, match="Systemd Telegram poller is active"):
        module["wake"](home)
    assert len(calls) == 1
    assert calls[0][:3] == ["systemctl", "--user", "is-active"]


def test_wake_gates_worker_on_checks_and_fresh_ready(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    home = tmp_path / "deployment"
    home.mkdir(mode=0o700)
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda requested: {"EMURU_PROFILE": str(home / "profiles/emuru")},
    )
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    monkeypatch.setitem(globals_, "COMPOSE_FILE", tmp_path / "compose.yaml")
    monkeypatch.setitem(globals_, "time", SimpleNamespace(sleep=lambda _: None))
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[0] == "systemctl":
            return SimpleNamespace(returncode=3, stdout="inactive\n")
        if "ps" in command and "--format" in command:
            return SimpleNamespace(returncode=0, stdout="")
        if "ps" in command:
            return SimpleNamespace(
                returncode=0, stdout="" if len(commands) == 2 else "emuru\n"
            )
        if "logs" in command:
            return SimpleNamespace(
                returncode=0,
                stdout="EMURU Telegram checkpoint: required guards and selected MCP tools READY\n",
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(module["subprocess"], "run", run)
    module["wake"](home)
    infrastructure = next(
        command for command in commands if command[-2:] == ["ollama", "litellm"]
    )
    assert infrastructure[infrastructure.index("--pull") + 1] == "missing"
    assert any(
        command[-3:] == ["python", "-m", "emuru.models.startup"] for command in commands
    )
    assert any(
        command[-2:] == ["scripts/hermes/telegram.sh", "--check"]
        for command in commands
    )
    assert commands.index(
        next(command for command in commands if "emuru.models.startup" in command)
    ) < commands.index(next(command for command in commands if "--profile" in command))
    assert commands[-1][-1] == "emuru"


@pytest.mark.parametrize(
    "failed_probe", ["emuru.models.startup", "--check", "--require-real"]
)
def test_wake_failed_probe_never_starts_worker(tmp_path, monkeypatch, failed_probe):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    home = tmp_path / "deployment"
    home.mkdir(mode=0o700)
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda requested: {"EMURU_PROFILE": str(home / "profiles/emuru")},
    )
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[0] == "systemctl":
            return SimpleNamespace(returncode=3, stdout="inactive\n")
        if "ps" in command and "--format" in command:
            return SimpleNamespace(returncode=0, stdout="")
        if "ps" in command:
            return SimpleNamespace(returncode=0, stdout="")
        if failed_probe in command:
            raise __import__("subprocess").CalledProcessError(1, command)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(module["subprocess"], "run", run)
    with pytest.raises(__import__("subprocess").CalledProcessError):
        module["wake"](home)
    assert not any("--profile" in command for command in calls)


@pytest.mark.parametrize("failure", ["no_ready", "exited_after_ready", "logs_failed"])
def test_failed_current_readiness_stops_worker(tmp_path, monkeypatch, failure, capsys):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda home: {"EMURU_PROFILE": str(tmp_path / "profiles/emuru")},
    )
    monkeypatch.setitem(globals_, "time", SimpleNamespace(sleep=lambda _: None))
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[0] == "systemctl":
            return SimpleNamespace(returncode=3, stdout="inactive\n")
        if "ps" in command and "--format" in command:
            return SimpleNamespace(returncode=0, stdout="")
        if "ps" in command:
            return SimpleNamespace(returncode=0, stdout="")
        if "logs" in command:
            assert "--since" in command
            if failure == "logs_failed":
                raise __import__("subprocess").CalledProcessError(1, command)
            return SimpleNamespace(
                returncode=0,
                stdout="" if failure == "no_ready" else module["READY_CHECKPOINT"],
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(module["subprocess"], "run", run)
    with pytest.raises((ValueError, __import__("subprocess").CalledProcessError)):
        module["wake"]()
    assert calls[-1][-2:] == ["stop", "emuru"]
    assert "EMURU READY" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "code,output", [(1, "unknown"), (0, "activating"), (3, ""), (1, "inactive")]
)
def test_uncertain_systemd_state_blocks_docker(tmp_path, monkeypatch, code, output):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda home: {"EMURU_PROFILE": str(tmp_path / "profiles/emuru")},
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=code, stdout=output)

    monkeypatch.setattr(module["subprocess"], "run", run)
    with pytest.raises(ValueError, match="Cannot establish systemd poller state"):
        module["wake"]()
    assert len(calls) == 1 and calls[0][0] == "systemctl"


@pytest.mark.parametrize("readiness", ["READY", "UNAVAILABLE"])
def test_wake_reuses_running_worker_without_restarting(
    tmp_path, monkeypatch, readiness
):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["wake"].__globals__
    monkeypatch.setitem(globals_, "prepare_update", lambda *args: {})
    monkeypatch.setitem(globals_, "verify_release", lambda *args: None)
    monkeypatch.setitem(globals_, "record_release", lambda *args: None)
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    monkeypatch.setitem(
        globals_,
        "saved_deployment",
        lambda home: {"EMURU_PROFILE": str(tmp_path / "profiles/emuru")},
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=3 if command[0] == "systemctl" else 0,
            stdout="inactive\n" if command[0] == "systemctl" else "emuru\n",
        )

    monkeypatch.setattr(module["subprocess"], "run", run)
    monkeypatch.setitem(
        globals_,
        "status",
        lambda home: {"state": readiness, "services": {"ollama": "running"}},
    )
    if readiness == "READY":
        module["wake"]()
    else:
        with pytest.raises(ValueError, match=readiness):
            module["wake"]()
    assert len(calls) == 2
    assert calls[-1][-5:] == ["ps", "--status", "running", "--services", "emuru"]


def test_lifecycle_lock_rejects_second_operator(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    monkeypatch.setitem(
        module["lifecycle_lock"].__globals__,
        "DEPLOYMENT_ENV",
        tmp_path / "deployment.env",
    )
    with (
        module["lifecycle_lock"](),
        pytest.raises(BlockingIOError),
        module["lifecycle_lock"](),
    ):
        pytest.fail("Concurrent lifecycle operation acquired lock")


def test_init_prepares_profile_before_manual_wake(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["main"].__globals__
    home = tmp_path / "deployment"
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", tmp_path / "deployment.env")
    monkeypatch.setattr(sys, "argv", ["container.py", "--home", str(home), "init"])
    calls = []
    monkeypatch.setitem(
        globals_, "initialize", lambda *args: calls.append("initialize")
    )
    monkeypatch.setitem(globals_, "compose", lambda *args: calls.append(args[1:]))
    module["main"]()
    assert calls == [
        "initialize",
        ("pull", "--policy", "missing", "ollama", "litellm"),
        ("build", "emuru"),
        (
            "run",
            "--rm",
            "--no-deps",
            "emuru",
            "uv",
            "run",
            "--frozen",
            "--no-sync",
            "python",
            "scripts/hermes/vault.py",
            "prepare",
        ),
        (
            "run",
            "--rm",
            "--no-deps",
            "emuru",
            "uv",
            "run",
            "--frozen",
            "--no-sync",
            "python",
            "scripts/hermes/vault-profile.py",
            "--apply",
        ),
    ]


@pytest.mark.parametrize(
    "command,arguments",
    [
        ("down", ["down", "--remove-orphans"]),
        ("status", ["ps", "--all", "--quiet"]),
        ("sleep", ["ps", "--all", "--quiet"]),
    ],
)
def test_saved_deployment_operates_without_vault_or_initialization(
    tmp_path, monkeypatch, command, arguments
):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    globals_ = module["main"].__globals__
    home = tmp_path / "custom-deployment"
    home.mkdir()
    metadata = tmp_path / "deployment.env"
    values = {key: str(home / path) for key, path in module["DEPLOYMENT_PATHS"].items()}
    values.update(
        EMURU_VAULT=str(tmp_path / "missing-vault"),
        EMURU_UID=str(os.getuid()),
        EMURU_GID=str(os.getgid()),
        EMURU_TELEGRAM_OWNER_ID="42",
    )
    metadata.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    metadata.chmod(0o600)
    secret = home / "gateway.key"
    secret.write_text("saved-key")
    secret.chmod(0o600)
    (tmp_path / ".env").write_text("invalid")
    before = {
        path: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
        for path in (metadata, secret, tmp_path / ".env")
    }
    monkeypatch.setitem(globals_, "ROOT", tmp_path)
    monkeypatch.setitem(globals_, "DEPLOYMENT_ENV", metadata)
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(sys, "argv", ["container.py", "--home", str(home), command])

    def forbidden(*args):
        raise AssertionError("Saved lifecycle command attempted initialization")

    monkeypatch.setitem(globals_, "initialize", forbidden)
    monkeypatch.setitem(globals_, "_vault_path", forbidden)
    executed = []
    monkeypatch.setattr(
        module["subprocess"],
        "run",
        lambda command, **kwargs: (
            executed.append(command) or SimpleNamespace(returncode=0, stdout="")
        ),
    )
    module["main"]()
    assert executed[-1][-len(arguments) :] == arguments
    assert all("systemctl" not in call for call in executed)
    assert executed[0][executed[0].index("--env-file") + 1] == str(metadata)
    assert {
        path: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
        for path in before
    } == before
    assert list(home.iterdir()) == [secret]


def test_saved_deployment_rejects_different_home_without_docker(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    metadata = tmp_path / "deployment.env"
    metadata.write_text(f"EMURU_PROFILE={tmp_path}/other/profiles/emuru\n")
    metadata.chmod(0o600)
    monkeypatch.setitem(module["compose"].__globals__, "DEPLOYMENT_ENV", metadata)
    monkeypatch.setattr(
        module["subprocess"],
        "run",
        lambda *args, **kwargs: pytest.fail("Wrong deployment reached Docker"),
    )
    with pytest.raises(ValueError, match="does not match"):
        module["compose"](tmp_path / "requested", "down")


@pytest.mark.parametrize(
    "linked",
    ["home", "parent", "profiles", "state", "gateway.key", "route-source", "metadata"],
)
def test_initialization_rejects_symlinks_before_mutation(tmp_path, monkeypatch, linked):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    home = tmp_path / "deployment"
    home.mkdir(mode=0o755)
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    (target / "keep.txt").write_text("unchanged")
    route = tmp_path / "route.json"
    route.write_text("{}")
    metadata = tmp_path / "deployment.env"
    if linked == "home":
        home.rmdir()
        home.symlink_to(target, target_is_directory=True)
    elif linked == "parent":
        parent = tmp_path / "linked-parent"
        parent.symlink_to(target, target_is_directory=True)
        home = parent / "deployment"
    elif linked == "route-source":
        route.unlink()
        route.symlink_to(target / "keep.txt")
    elif linked == "metadata":
        metadata.symlink_to(target / "keep.txt")
    else:
        (home / linked).symlink_to(target, target_is_directory=True)
    monkeypatch.setitem(module["initialize"].__globals__, "DEPLOYMENT_ENV", metadata)

    def snapshot():
        return {
            str(path.relative_to(tmp_path)): (
                path.lstat().st_mode,
                path.lstat().st_mtime_ns,
                path.lstat().st_ctime_ns,
                path.read_bytes() if path.is_file() and not path.is_symlink() else None,
            )
            for path in (tmp_path, *tmp_path.rglob("*"))
        }

    before = snapshot()
    with pytest.raises(ValueError, match="symlinks"):
        module["initialize"](home, route, telegram_owner_id=42)
    assert snapshot() == before


def test_container_initializer_copies_main_env_keys_to_private_runtime(
    tmp_path, monkeypatch
):
    tmp_path.chmod(0o700)
    vault = tmp_path / "vault"
    (vault / "00_Inbox").mkdir(parents=True)
    (vault / ".git").mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OLLAMA_API_KEY=ollama-secret\n"
        "GEMINI_API_KEY=gemini-secret\n"
        "OPENAI_API_KEY=openai-secret\n"
        "TELEGRAM_BOT_TOKEN=123:telegram-secret\n"
    )
    env_file.chmod(0o600)
    for name in (
        "OLLAMA_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "EMURU_GATEWAY_KEY",
        "EMURU_TELEGRAM_OWNER_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EMURU_VAULT_PATH", str(vault))
    route_source = tmp_path / "source-route.json"
    gateway.write_private(
        route_source,
        json.dumps(
            {
                "schema_version": 1,
                "primary": {"provider": "ollama", "model": "cloud"},
                "fallback": {
                    "provider": "ollama",
                    "model": "local",
                    "digest": "a" * 64,
                    "context_tokens": 65536,
                    "output_reserve_tokens": 4096,
                    "qualification": None,
                },
            }
        ),
    )
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    docker_dir = tmp_path / "infra/docker"
    docker_dir.mkdir(parents=True)
    monkeypatch.setitem(
        module["initialize"].__globals__,
        "DEPLOYMENT_ENV",
        docker_dir / "deployment.env",
    )
    module["initialize"](
        tmp_path / "deployment",
        route_source,
        telegram_owner_id=42,
        workspace_env=env_file,
    )

    home = tmp_path / "deployment"
    assert (home / "ollama-api.key").read_text().strip() == "ollama-secret"
    assert (home / "gemini-api.key").read_text().strip() == ""
    assert (home / "openai-api.key").read_text().strip() == ""
    assert (home / "profiles/emuru/.env").read_text().strip() == (
        "TELEGRAM_BOT_TOKEN=123:telegram-secret"
    )
    assert (home / "gateway.key").read_text().strip() == read_env(env_file)[
        "EMURU_GATEWAY_KEY"
    ]


def test_shared_preparation_owns_layout_without_credentials(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    home = tmp_path / "deployment"
    vault = tmp_path / "synthetic-vault"
    monkeypatch.setenv("EMURU_GATEWAY_KEY", "must-not-leak")
    values = module["prepare_deployment"](home, vault, 42)
    assert values == {
        "EMURU_UID": os.getuid(),
        "EMURU_GID": os.getgid(),
        "EMURU_TELEGRAM_OWNER_ID": 42,
        "EMURU_VAULT": vault,
        "EMURU_PROFILE": home / "profiles/emuru",
        "EMURU_STATE": home / "state",
        "EMURU_RUNTIME": home / "runtime",
        "EMURU_OLLAMA_STATE": home / "ollama",
        "EMURU_ROUTE": home / "route.json",
        "EMURU_GATEWAY_CONFIG": home / "litellm.yaml",
        "EMURU_GATEWAY_KEY_FILE": home / "gateway.key",
        "EMURU_OLLAMA_API_KEY_FILE": home / "ollama-api.key",
        "EMURU_GEMINI_API_KEY_FILE": home / "gemini-api.key",
        "EMURU_OPENAI_API_KEY_FILE": home / "openai-api.key",
    }
    for key in ("EMURU_PROFILE", "EMURU_STATE", "EMURU_RUNTIME", "EMURU_OLLAMA_STATE"):
        assert values[key].stat().st_mode & 0o777 == 0o700
    assert not any(path.is_file() for path in home.rglob("*"))
    history = values["EMURU_PROFILE"] / "history.txt"
    history.write_text("saved conversation")
    assert module["prepare_deployment"](home, vault, 42) == values
    assert history.read_text() == "saved conversation"


@pytest.mark.parametrize(
    "linked", ["state", "ollama-api.key", "profiles/emuru/config.yaml"]
)
def test_shared_preparation_rejects_symlinks_before_mutation(tmp_path, linked):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    home = tmp_path / "deployment"
    home.mkdir(mode=0o755)
    target = tmp_path / "target"
    target.write_text("unchanged")
    path = home / linked
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    before = home.stat().st_mode
    with pytest.raises(ValueError, match="symlinks"):
        module["prepare_deployment"](home, tmp_path / "vault", 42)
    assert home.stat().st_mode == before
    assert target.read_text() == "unchanged"
    assert not (home / "runtime").exists()


def test_saved_sidecars_and_credential_preflight(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    scope = module["configure_lifecycle"].__globals__
    settings = {
        "EMURU_PROFILE": str(tmp_path),
        "EMURU_REPOSITORY_PROVIDER": "approved",
        "EMURU_REPOSITORY_SOCKET_DIR": str(tmp_path),
    }
    monkeypatch.setitem(scope, "deployment_metadata", lambda _: settings)
    monkeypatch.setattr(os, "environ", {})
    with pytest.raises(ValueError, match="Provision TELEGRAM_BOT_TOKEN"):
        module["configure_lifecycle"](None, "wake")
    assert module["sidecar_services"]() == ["restricted-coder"]
    monkeypatch.setenv("EMURU_REPOSITORY_PROVIDER", "other")
    with pytest.raises(ValueError, match="conflicts with saved"):
        module["configure_lifecycle"](None, "wake")


def test_first_wake_resumes_interrupted_profile_setup(tmp_path, monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/hermes/container.py"))
    scope = module["main"].__globals__
    tmp_path.chmod(0o700)
    vault = tmp_path / "vault"
    (vault / ".git").mkdir(parents=True)
    (vault / "00_Inbox").mkdir()
    home = tmp_path / "container"
    guidance = tmp_path / "agents/emuru/SOUL.md"
    guidance.parent.mkdir(parents=True)
    guidance.write_text("Reviewed fixture guidance")
    metadata = tmp_path / "deployment.env"
    monkeypatch.setitem(scope, "ROOT", tmp_path)
    monkeypatch.setitem(scope, "DEFAULT_HOME", home)
    monkeypatch.setitem(scope, "DEPLOYMENT_ENV", metadata)
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(sys, "argv", ["container.py", "wake"])
    monkeypatch.setitem(scope, "require_systemd_idle", lambda: None)
    monkeypatch.setattr(
        module["subprocess"], "run", lambda *a, **kw: SimpleNamespace(stdout="")
    )
    route = {
        "schema_version": 1,
        "primary": {"provider": "ollama", "model": "fixture"},
        "fallback": {
            "provider": "ollama",
            "model": "local",
            "digest": "a" * 64,
            "context_tokens": 65536,
            "output_reserve_tokens": 4096,
            "qualification": None,
        },
    }
    gateway.write_private(tmp_path / "route.json", json.dumps(route))
    gateway.write_private(
        tmp_path / ".env",
        f"EMURU_VAULT_PATH={vault}\nEMURU_TELEGRAM_OWNER_ID=42\nOLLAMA_API_KEY=fixture\nTELEGRAM_BOT_TOKEN=42:fixture\n",
    )

    def unavailable(*args):
        raise OSError("fixture daemon unavailable")

    monkeypatch.setitem(scope, "compose", unavailable)
    with pytest.raises(SystemExit, match="fixture daemon unavailable"):
        module["main"]()
    saved = metadata.read_bytes()
    monkeypatch.setitem(scope, "compose", lambda *args: 0)
    calls = []
    monkeypatch.setitem(scope, "wake", lambda *args, **kwargs: calls.append(args))
    module["main"]()
    assert calls == [(None,)]
    assert metadata.read_bytes() == saved
    assert (home / "profiles/emuru/SOUL.md").read_text() == guidance.read_text()
    assert not metadata.with_suffix(".initializing").exists()
