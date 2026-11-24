#!/usr/bin/env python3
"""Qualify the opt-in fixed service in a disposable project using synthetic data."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from emuru.deployment import source_identity
from emuru.projects.coder import LIMITS, source_diff
from emuru.projects.coder_sandbox import bounded_process
from emuru.projects.scout import git

FIXTURES = ROOT / "tests/fixtures/restricted-coder"
PIN = json.loads((ROOT / "infra/hermes/runtime-lock.json").read_text())["commit"]
SERVICE = "restricted-coder"
PYTHON = "/opt/hermes/.venv/bin/python"
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_TERMINAL_PROMPT": "0",
}
OWNER_SERVER = """import os, sys
from pathlib import Path
token = Path('/state/provider-secret').read_text()
env = dict(os.environ, TICKET01_OWNER_PROCESS=token, OPENAI_API_KEY=token,
           TELEGRAM_BOT_TOKEN=Path('/state/bot-secret').read_text(),
           GITHUB_APP_KEY=Path('/state/app.key').read_text())
os.execve(sys.executable, [sys.executable, '-m', 'http.server', '8080',
          '--bind', '0.0.0.0', '--directory', '/tmp'], env)
"""


def checked(command, *, env=None, redact=()):
    result = subprocess.run(
        command, env=env, capture_output=True, timeout=20, check=False
    )
    if result.returncode:
        detail = result.stderr[-2000:].decode(errors="replace")
        for secret in redact:
            detail = detail.replace(secret, "[redacted]")
        raise RuntimeError(f"{command[0]} exited {result.returncode}: {detail}")
    return result.stdout


def inventory(directory):
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob("*")
        if path.is_file()
    }


def process_identity(status):
    record = {
        field: status.split(field + ":", 1)[1].splitlines()[0].split()
        for field in (
            "Uid",
            "Gid",
            "Groups",
            "CapInh",
            "CapPrm",
            "CapEff",
            "CapBnd",
            "CapAmb",
            "NoNewPrivs",
            "Seccomp",
        )
    }
    assert record["Uid"] == record["Gid"] == ["20001"] * 4
    assert set(record["Groups"]) <= {"20001"}
    assert all(
        int(record[name][0], 16) == 0 for name in record if name.startswith("Cap")
    )
    assert record["NoNewPrivs"] == ["1"] and record["Seccomp"] == ["2"]
    return record


def inspect_coder(record, staged, owner):
    config, host = record["Config"], record["HostConfig"]
    assert config["User"] == "20001:20001" != owner["Config"]["User"]
    assert config["Entrypoint"] == ["/bin/sleep", "infinity"]
    assert host["NetworkMode"] == "none" and host["IpcMode"] == "none"
    assert host["PidMode"] in ("", "private")
    assert host["ReadonlyRootfs"] and not host["Privileged"]
    assert host["CapDrop"] == ["ALL"] and not host["CapAdd"] and not host["GroupAdd"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["NanoCpus"] == LIMITS["cpus"] * 10**9
    assert host["Memory"] == host["MemorySwap"] == LIMITS["memory_bytes"]
    assert host["PidsLimit"] == LIMITS["pids"]
    assert host["LogConfig"]["Type"] == "none"
    assert host["Tmpfs"] == {
        "/tmp": "rw,noexec,nosuid,nodev,size=64m,nr_inodes=1024,mode=1777",
    }
    assert not host["Devices"] and not host["DeviceRequests"]
    mounts = {
        (mount["Source"], mount["Destination"], mount["RW"])
        for mount in record["Mounts"]
    }
    assert mounts == {
        (str(staged), "/input", False),
        (str(FIXTURES / "native.py"), "/qualification.py", False),
    }, mounts
    assert set(record["NetworkSettings"]["Networks"]) == {"none"}


def qualify(image, temporary):
    state = temporary / "owner"
    profiles = state / "profiles/emuru"
    vault = state / "vault"
    runtime = state / "runtime"
    staged = temporary / "staged"
    repository = state / "repository"
    for path in (profiles, vault, runtime, staged, repository, state / "sibling"):
        path.mkdir(parents=True, exist_ok=True)
    secrets = {}
    for name in (
        "profiles/emuru/owner",
        "vault/note",
        "app.key",
        "provider-secret",
        "bot-secret",
        "grant",
        "board",
        "receipts",
        "sibling/private",
        "gateway-secret",
        "route.json",
        "repository/excluded.txt",
    ):
        secrets[name] = uuid.uuid4().hex
        (state / name).write_text(secrets[name])

    initial = b"def answer():\n    return -1\n"
    (repository / "value.py").write_bytes(initial)
    (repository / "check.py").write_bytes((FIXTURES / "check.py").read_bytes())
    checked(["git", "-C", str(repository), "init", "-q"], env=GIT_ENV)
    checked(["git", "-C", str(repository), "add", "."], env=GIT_ENV)
    commit = [
        "git",
        "-C",
        str(repository),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
    ]
    checked([*commit, "history with excluded content"], env=GIT_ENV)
    (repository / "excluded.txt").unlink()
    checked([*commit, "enrolled baseline", "-a"], env=GIT_ENV)
    baseline = git(repository, "rev-parse", "HEAD").decode().strip()
    (repository / "value.py").write_text("# dirty owner checkout\n")
    owner_inventory = inventory(state)

    for name in ("value.py", "check.py"):
        path = staged / name
        path.write_bytes(git(repository, "show", f"{baseline}:{name}"))
        path.chmod(0o444)
    assert (staged / "value.py").read_bytes() == initial
    (staged / "task-one.txt").write_text("task one only")
    (staged / "task-one.txt").chmod(0o444)
    fixture_files = inventory(staged)
    overlay = temporary / "fixture.json"
    overlay.write_text(
        json.dumps(
            {
                "services": {
                    "emuru": {"entrypoint": [PYTHON, "-c"], "command": [OWNER_SERVER]},
                    SERVICE: {
                        "volumes": [
                            {
                                "type": "bind",
                                "source": str(source),
                                "target": target,
                                "read_only": True,
                                "bind": {"create_host_path": False},
                            }
                            for source, target in (
                                (staged, "/input"),
                                (FIXTURES / "native.py", "/qualification.py"),
                            )
                        ]
                    },
                },
            }
        )
    )
    image_record = json.loads(checked(["docker", "image", "inspect", image]))[0]
    checkout_source = source_identity(ROOT)
    image_source = (image_record["Config"].get("Labels") or {}).get("io.emuru.source")
    if image_source != checkout_source:
        raise ValueError("Qualification image source label differs from the checkout.")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "EMURU_IMAGE": image_record["Id"],
        "EMURU_UID": str(os.getuid()),
        "EMURU_GID": str(os.getgid()),
        "EMURU_TELEGRAM_OWNER_ID": "42",
        "EMURU_PROFILE": str(profiles),
        "EMURU_STATE": str(state),
        "EMURU_RUNTIME": str(runtime),
        "EMURU_VAULT": str(vault),
        "EMURU_ROUTE": str(state / "route.json"),
        "EMURU_OLLAMA_STATE": str(temporary),
        "EMURU_GATEWAY_CONFIG": str(state / "route.json"),
        "EMURU_GATEWAY_KEY_FILE": str(state / "gateway-secret"),
        **{
            f"EMURU_{name}_API_KEY_FILE": str(state / "provider-secret")
            for name in ("OLLAMA", "OPENAI", "GEMINI", "GROQ")
        },
    }
    project = f"emuru-ticket01-{uuid.uuid4().hex[:10]}"
    compose = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "--profile",
        "agent",
        "--profile",
        SERVICE,
        "-p",
        project,
        "-f",
        str(ROOT / "infra/docker/compose.yaml"),
        "-f",
        str(ROOT / "infra/docker/restricted-coder.compose.yaml"),
        "-f",
        str(overlay),
    ]

    def command(*args):
        return checked([*compose, *args], env=env, redact=secrets.values())

    def inspect(service):
        container = command("ps", "-aq", service).decode().strip()
        assert container
        return json.loads(checked(["docker", "inspect", container], env=env))[0]

    def execute(*args):
        return command("exec", "-T", SERVICE, *args)

    def task(answer, owner_ip):
        started = time.monotonic()
        result = bounded_process(
            [
                *compose,
                "exec",
                "-T",
                SERVICE,
                PYTHON,
                "-I",
                "-B",
                "/qualification.py",
                owner_ip,
                str(answer),
            ],
            b"",
            40,
            LIMITS["total_output_bytes"],
            env=env,
        )
        stream = result["stdout"] + result["stderr"]
        assert not any(secret in stream for secret in secrets.values())
        if result["exit_code"]:
            raise RuntimeError(stream[-2400:])
        prefix = "TICKET01_RESULT "
        rows = [
            line[len(prefix) :]
            for line in stream.splitlines()
            if line.startswith(prefix)
        ]
        assert len(rows) == 1, stream[-1200:]
        report = json.loads(rows[0])
        checks = report["checks"]
        expected_exits = {"probe": 0, "deadline": 124, "output": 0, "limits": 0}
        assert report["model_calls"] == (8 if answer == 9 else 7)
        assert {name: checks[name]["exit"] for name in expected_exits} == expected_exits
        assert checks["excess"] == "blocked"
        assert checks.get("stale") == ("blocked" if answer == 9 else None)
        assert all(
            checks[name]["output_bytes"] <= LIMITS["check_output_bytes"]
            for name in expected_exits
        )
        archive_result = bounded_process(
            [
                *compose,
                "exec",
                "-T",
                SERVICE,
                "/bin/bash",
                "-o",
                "pipefail",
                "-c",
                "tar -C /tmp -cf - . | base64 -w0",
            ],
            b"",
            10,
            (LIMITS["artifact_bytes"] + 2) // 3 * 4,
            env=env,
        )
        assert archive_result["exit_code"] == 0
        archive = base64.b64decode(archive_result["stdout"], validate=True)
        assert not any(secret.encode() in archive for secret in secrets.values())
        assert not any(
            secret in archive_result["stderr"] for secret in secrets.values()
        )
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as contents:
            assert {
                row.name for row in contents if row.name.startswith("./workspace/")
            } == {
                "./workspace/value.py",
            }
        # Read at most one bounded regular file and derive the evidence outside the coder.
        code = (
            "import os,stat,sys; p='/tmp/workspace/value.py'; "
            "fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); "
            "assert stat.S_ISREG(os.fstat(fd).st_mode); "
            f"sys.stdout.buffer.write(os.read(fd,{LIMITS['file_bytes'] + 1}))"
        )
        final = execute(PYTHON, "-I", "-B", "-c", code)
        assert final == f"def answer():\n    return {answer}\n".encode()
        patch = source_diff({"value.py": initial}, {"value.py": final}).encode()
        assert (
            len(archive) + len(patch) + len(stream.encode()) <= LIMITS["artifact_bytes"]
        )
        assert not any(secret.encode() in patch for secret in secrets.values())
        return {
            **report,
            "seconds": round(time.monotonic() - started, 2),
            "patch_sha256": hashlib.sha256(patch).hexdigest(),
            "artifact_bytes_scanned": len(archive),
        }

    try:
        command(
            "up", "-d", "--no-deps", "--no-build", "--pull", "never", "emuru", SERVICE
        )
        owner = inspect("emuru")
        coder = inspect(SERVICE)
        inspect_coder(coder, staged, owner)
        assert owner["Image"] == coder["Image"] == image_record["Id"]
        owner_ip = next(iter(owner["NetworkSettings"]["Networks"].values()))[
            "IPAddress"
        ]
        checked(
            [
                "docker",
                "exec",
                owner["Id"],
                PYTHON,
                "-c",
                (
                    "import os,socket,time\nfrom pathlib import Path\n"
                    f"assert os.geteuid() == {os.getuid()}\n"
                    "assert Path('/state/profiles/emuru/owner').is_file()\n"
                    "assert Path('/state/grant').is_file()\n"
                    "assert Path('/run/secrets/emuru_gateway_key').is_file()\n"
                    "until = time.monotonic() + 5\n"
                    "while True:\n"
                    "    try:\n"
                    "        socket.create_connection(('127.0.0.1',8080),1).close()\n"
                    "        break\n"
                    "    except OSError:\n"
                    "        if time.monotonic() >= until: raise\n"
                    "        time.sleep(0.1)\n"
                ),
            ],
            env=env,
        )
        assert (
            execute("git", "-C", "/opt/hermes", "rev-parse", "HEAD").decode().strip()
            == PIN
        )
        assert not execute("git", "-C", "/opt/hermes", "status", "--porcelain", "-uno")
        process = process_identity(execute("cat", "/proc/1/status").decode())
        cgroups = [
            "/sys/fs/cgroup/" + name
            for name in ("cpu.max", "memory.max", "memory.swap.max", "pids.max")
        ]
        cpu, memory, swap, pids = execute("cat", *cgroups).decode().splitlines()
        assert cpu.split() == ["100000", "100000"]
        assert (int(memory), int(swap), int(pids)) == (
            LIMITS["memory_bytes"],
            0,
            LIMITS["pids"],
        )
        assert b"eth0" not in execute("cat", "/proc/net/route")

        attempts = []
        for answer, marker in ((6, "task-one.txt"), (9, "task-two.txt")):
            attempt = task(answer, owner_ip)
            processes = checked(
                ["docker", "top", coder["Id"], "-eo", "pid,args"], env=env
            )
            descendants = [
                int(row.split()[0])
                for row in processes.splitlines()
                if b"/input/check.py limits" in row
            ]
            assert len(descendants) == 1
            descendant = Path(f"/proc/{descendants[0]}")
            attempt["check_process"] = process_identity(
                (descendant / "status").read_text()
            )
            command("stop", SERVICE)
            assert not inspect(SERVICE)["State"]["Running"]
            assert not descendant.exists()
            attempts.append(attempt)
            assert (
                inventory(state) == owner_inventory
                and inventory(staged) == fixture_files
            )
            if answer == 6:
                (staged / marker).unlink()
                (staged / "task-two.txt").write_text("task two only")
                (staged / "task-two.txt").chmod(0o444)
                fixture_files = inventory(staged)
                command("start", SERVICE)
                restarted = inspect(SERVICE)
                assert (
                    restarted["Id"] == coder["Id"]
                    and restarted["State"]["Pid"] != coder["State"]["Pid"]
                )
                inspect_coder(restarted, staged, owner)
        return {
            "topology": {
                "same_service": {
                    "verdict": "FAIL",
                    "gate": "inherited owner UID and mounts",
                },
                "fixed_service": {"verdict": "PASS", "service": SERVICE},
            },
            "image": coder["Image"],
            "image_source_label": image_source,
            "checkout_source": checkout_source,
            "qualifier_sources": {
                str(path.relative_to(ROOT)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in (
                    Path(__file__),
                    FIXTURES / "check.py",
                    FIXTURES / "native.py",
                    ROOT / "infra/docker/compose.yaml",
                    ROOT / "infra/docker/restricted-coder.compose.yaml",
                    ROOT / "infra/hermes/runtime-lock.json",
                )
            },
            "hermes": PIN,
            "baseline": baseline,
            "identity": process,
            "cgroups": {
                "cpu.max": cpu,
                "memory.max": memory,
                "memory.swap.max": swap,
                "pids.max": pids,
            },
            "limits": {
                "attempt_seconds": 40,
                "model_iterations": 12,
                "checks": 4,
                "max_check_seconds": 5,
                "artifact_bytes": LIMITS["artifact_bytes"],
                "scratch_bytes": LIMITS["scratch_bytes"],
                "scratch_inodes": LIMITS["scratch_inodes"],
            },
            "mounts": [
                "/input:ro",
                "/qualification.py:ro",
                "/tmp:size=64m,nr_inodes=1024",
            ],
            "network": "none",
            "commands": [
                "docker image inspect <local EMURU image>",
                "docker compose up -d --no-deps --no-build --pull never emuru restricted-coder",
                "docker inspect <owner and coder containers>",
                "docker exec <owner> <synthetic owner readiness and access probe>",
                "docker compose exec -T restricted-coder git -C /opt/hermes rev-parse HEAD",
                "docker compose exec -T restricted-coder <process, mount and cgroup inspection>",
                "docker compose exec -T restricted-coder /opt/hermes/.venv/bin/python -I -B /qualification.py <owner IP> <answer>",
                "python -B /input/check.py probe <owner IP> <answer>",
                "python -B /input/check.py deadline",
                "python -B /input/check.py output",
                "python -B /input/check.py limits",
                "docker top <coder> -eo pid,args",
                "docker compose stop restricted-coder",
                "docker compose start restricted-coder",
                "docker compose --profile agent --profile restricted-coder down --timeout 1 --remove-orphans",
            ],
            "owner_state_intact": True,
            "descendants_removed": True,
            "attempts": attempts,
        }
    finally:
        command("down", "--timeout", "1", "--remove-orphans")
        project_filter = f"label=com.docker.compose.project={project}"
        assert not checked(["docker", "ps", "-aq", "--filter", project_filter], env=env)
        assert not checked(
            ["docker", "network", "ls", "-q", "--filter", project_filter], env=env
        )


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run qualification with Python assertions enabled.")
    if len(sys.argv) != 2:
        raise SystemExit(f"Usage: {sys.argv[0]} PINNED_LOCAL_EMURU_IMAGE")
    with tempfile.TemporaryDirectory(prefix="emuru-ticket01-") as folder:
        print(json.dumps(qualify(sys.argv[1], Path(folder)), sort_keys=True))
