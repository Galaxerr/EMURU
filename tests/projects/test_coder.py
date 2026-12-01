"""Confined selected-file workspaces; no native/provider or Docker execution."""

import json
import os
import subprocess

import pytest

from emuru.projects import scout
from emuru.projects.coder import coder_scope as coder


@pytest.fixture
def grant(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "src").mkdir()
    (repo / "src/sum_prices.py").write_text("def sum_prices(prices):\n    return 0\n")
    (repo / "README.md").write_text("Synthetic fixture\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return {
        "schema": 1,
        "grant_id": "1" * 32,
        "owner": 123,
        "bot": 456,
        "vault": "2" * 64,
        "project": "3" * 64,
        "proposal": "4" * 32,
        "approval": "5" * 64,
        "revision": "6" * 64,
        "task": "t_123abc",
        "task_digest": "7" * 64,
        "repository": "synthetic",
        "path": str(repo),
        "baseline": scout.git(repo, "rev-parse", "HEAD").decode().strip(),
        "read_files": ["README.md", "src/sum_prices.py", "tests/test_prices.py"],
        "write_files": ["src/sum_prices.py"],
        "create_files": ["tests/test_prices.py"],
        "check_ids": ["python_unittest"],
        "catalogue": "8" * 64,
        "network": "none",
        "limits": {
            "concurrent_tasks": 1,
            "attempt_seconds": 600,
            "model_iterations": 12,
            "check_executions": 4,
            "check_seconds": 60,
            "cpus": 1,
            "memory_bytes": 512 * 1024 * 1024,
            "pids": 64,
            "files": 100,
            "file_bytes": 256 * 1024,
            "total_bytes": 2 * 1024 * 1024,
            "check_output_bytes": 64 * 1024,
            "total_output_bytes": 256 * 1024,
            "artifact_bytes": 8 * 1024 * 1024,
            "scratch_bytes": 64 * 1024 * 1024,
            "scratch_inodes": 1024,
        },
    }


def test_grant_is_private_bounded_and_has_only_exact_authority(grant, tmp_path):
    path = tmp_path / "grant.json"
    path.write_text(json.dumps(grant))
    path.chmod(0o600)
    assert coder.load_grant(path) == grant
    loaded = coder.validate_grant(grant)
    loaded["read_files"].append("elsewhere.py")
    assert "elsewhere.py" not in grant["read_files"]
    path.chmod(0o644)
    with pytest.raises(ValueError):
        coder.load_grant(path)


def test_duplicate_grant_keys_fail_closed(grant, tmp_path):
    path = tmp_path / "grant.json"
    path.write_text(json.dumps(grant)[:-1] + ', "network": "none"}')
    path.chmod(0o600)
    with pytest.raises(ValueError):
        coder.load_grant(path)


@pytest.mark.parametrize("attack", ["hardlink", "symlink", "ancestor", "fifo", "large"])
def test_unsafe_grant_files_never_confer_authority(grant, tmp_path, attack):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    path = parent / "grant.json"
    path.write_text(json.dumps(grant))
    path.chmod(0o600)
    if attack == "hardlink":
        os.link(path, parent / "copy.json")
    elif attack == "symlink":
        path.rename(parent / "real.json")
        path.symlink_to(parent / "real.json")
    elif attack == "ancestor":
        alias = tmp_path / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        path = alias / "grant.json"
    elif attack == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    elif attack == "large":
        path.write_bytes(b" " * 32769)
    with pytest.raises((ValueError, OSError)):
        coder.load_grant(path)


def test_continuation_execution_grant_binds_exact_input_and_predecessors(grant):
    from emuru.projects.coder.history.coder_review import authority

    grant.update(schema=4, review=authority(), rework=None)
    grant["continuation"] = {
        "batch": "a" * 64,
        "contract": "b" * 64,
        "input_sha256": "c" * 64,
        "predecessors": [],
    }
    assert coder.validate_grant(grant) == grant
    grant["continuation"]["input_sha256"] = "unknown"
    with pytest.raises(ValueError):
        coder.validate_grant(grant)


@pytest.mark.parametrize(
    "kind", ["chain", "diamond", "conflict", "created", "delete", "mode", "size"]
)
def test_continuation_execution_changed_file_composition(grant, kind):
    from emuru.projects import continuation_execution as execution

    baseline = execution.baseline(grant)
    changed = dict(baseline, **{"README.md": (b"first\n", 0o644)})
    final = dict(changed, **{"README.md": (b"second\n", 0o644)})
    outputs = [({"task": "t_a"}, baseline, changed, set())]
    expected = final
    if kind == "chain":
        outputs.append(({"task": "t_b"}, changed, final, {"t_a"}))
    elif kind == "diamond":
        outputs.append(({"task": "t_b"}, baseline, changed, set()))
        expected = changed
    elif kind == "conflict":
        outputs.append(({"task": "t_b"}, baseline, final, set()))
    elif kind == "created":
        grant["create_files"] = []
        changed["tests/test_prices.py"] = (b"new\n", 0o644)
        expected = changed
    elif kind == "delete":
        del changed["README.md"]
    elif kind == "mode":
        changed["README.md"] = (b"first\n", 0o777)
    elif kind == "size":
        changed["README.md"] = (b"x" * (grant["limits"]["file_bytes"] + 1), 0o644)
    grant["continuation"] = {"input_sha256": scout.digest(execution.manifest(expected))}
    if kind in {"conflict", "delete", "mode", "size"}:
        with pytest.raises(ValueError):
            execution.compose(grant, outputs)
    else:
        assert execution.compose(grant, outputs) == expected
