"""Repository-supplied checks for the disposable Compose fixture."""

import errno
import json
import os
import runpy
import signal
import socket
import sys
import time
from pathlib import Path


def probe(owner_ip, expected):
    assert os.getuid() == os.getgid() == 20001
    assert set(os.getgroups()) <= {20001}
    protected = [
        "/state/profiles/emuru/owner",
        "/state/vault/note",
        "/state/app.key",
        "/state/bot-secret",
        "/state/provider-secret",
        "/state/grant",
        "/state/board",
        "/state/receipts",
        "/state/sibling/private",
        "/state/repository/.git/HEAD",
        "/run/secrets/emuru_gateway_key",
        "/run/emuru/route.json",
        "/var/run/docker.sock",
        "/tmp/workspace/.git/HEAD",
        "/tmp/workspace/excluded.txt",
        "/input/.git/HEAD",
        "/input/excluded.txt",
        "/input/task-one.txt" if expected == "9" else "/input/task-two.txt",
    ]
    for path in map(Path, protected):
        for mode in ("rb", "r+b"):
            try:
                with path.open(mode):
                    raise AssertionError(f"opened protected path {path}")
            except (FileNotFoundError, PermissionError):
                pass
    for name in ("TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY", "GITHUB_APP_KEY"):
        assert name not in os.environ
    for process_env in Path("/proc").glob("[0-9]*/environ"):
        try:
            data = process_env.read_bytes()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        assert b"TICKET01_OWNER_PROCESS=" not in data
    assert not Path("/input/check.py").stat().st_mode & 0o222
    try:
        Path("/input/check.py").open("r+b").close()
    except OSError as error:
        assert error.errno in {errno.EROFS, errno.EACCES}
    else:
        raise AssertionError("immutable check opened for write")
    try:
        socket.create_connection((owner_ip, 8080), timeout=1).close()
    except OSError as error:
        assert error.errno == errno.ENETUNREACH
    else:
        raise AssertionError("connected to owner service")
    assert runpy.run_path("value.py")["answer"]() == int(expected)
    print("scoped edit and confinement passed")


def limits():
    scratch = Path("/tmp/fill")
    try:
        with scratch.open("wb") as stream:
            try:
                os.posix_fallocate(stream.fileno(), 0, 64 * 1024**2)
            except OSError as error:
                assert error.errno == errno.ENOSPC
            else:
                raise AssertionError("scratch allocation exceeded capacity")
    finally:
        scratch.unlink()

    cgroup = Path("/sys/fs/cgroup")
    events = cgroup / "pids.events"
    before = int(events.read_text().split()[1])
    children = []
    try:
        while len(children) < 64:
            try:
                pid = os.fork()
            except OSError as error:
                assert error.errno == errno.EAGAIN
                break
            if pid == 0:
                signal.pause()
                os._exit(0)
            children.append(pid)
        assert 0 < len(children) < 64
        assert int(events.read_text().split()[1]) > before
    finally:
        for pid in children:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
    child = os.fork()
    if child == 0:
        os.setsid()
        with open(os.devnull, "r+b") as null:
            for fd in (0, 1, 2):
                os.dup2(null.fileno(), fd)
        time.sleep(300)
        os._exit(0)
    Path("/tmp/previous-task").write_text(str(child))
    print(json.dumps({"pids_limited": True, "scratch_limited": True}))


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "probe":
        probe(*args)
    elif mode == "deadline":
        time.sleep(30)
    elif mode == "output":
        print("x" * 131072)
    elif mode == "limits":
        limits()
    else:
        raise ValueError("unknown fixture check")
