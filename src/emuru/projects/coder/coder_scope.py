"""Validate coder scope and build canonical diffs for scoped repository edits.

Grant shape validation is not live spec/receipt authorization. Repository Python
never runs here; the caller serializes editing and offline check execution.
"""

import copy
import json
import os
import re
from pathlib import Path

from emuru.models.gateway import private_path
from emuru.projects.continuation_execution import is_rework
from emuru.projects.scout import MAX_FILE_BYTES, MAX_TOTAL_BYTES, selected_path
from emuru.vault.mutations import directory, private_directory, regular

LIMITS = {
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
}
_FIELDS = {
    "schema",
    "grant_id",
    "owner",
    "bot",
    "vault",
    "project",
    "proposal",
    "approval",
    "revision",
    "task",
    "task_digest",
    "repository",
    "path",
    "baseline",
    "read_files",
    "write_files",
    "create_files",
    "check_ids",
    "catalogue",
    "network",
    "limits",
}


def validate_grant(grant):
    """Validate frozen scope/ceilings, without consulting real board or vault state."""
    review = isinstance(grant, dict) and grant.get("schema") in {2, 3, 4}
    optional = (
        {"approval_reuse"} & grant.keys()
        if isinstance(grant, dict) and grant.get("schema") == 4
        else set()
    )
    if not isinstance(grant, dict) or set(grant) != _FIELDS | optional | (
        (
            {"review", "rework", "continuation"}
            if grant.get("schema") == 4
            else {"review", "rework"}
            if is_rework(grant)
            else {"review"}
        )
        if review
        else set()
    ):
        raise ValueError("Invalid coder grant fields.")
    if optional:
        reuse = grant["approval_reuse"]
        if reuse is not True and (
            not isinstance(reuse, str) or not re.fullmatch("[0-9a-f]{64}", reuse)
        ):
            raise ValueError("Invalid coder approval reuse authority.")
    if review:
        from emuru.projects.coder.history.coder_review import authority

        if (
            grant["review"] != authority()
            or type(grant["review"].get("schema")) is not int
            or grant["review"].get("enabled") is not True
        ):
            raise ValueError("Invalid or disabled review authority.")
    if grant["schema"] == 4:
        from emuru.projects.continuation_execution import validate

        validate(grant)
    if is_rework(grant):
        from emuru.projects.coder.history.coder_rework import validate_authority

        validate_authority(grant)
    patterns = {
        "grant_id": r"[0-9a-f]{32}",
        "proposal": r"[0-9a-f]{32}",
        "vault": r"[0-9a-f]{64}",
        "project": r"[0-9a-f]{64}",
        "approval": r"[0-9a-f]{64}",
        "revision": r"[0-9a-f]{64}",
        "task_digest": r"[0-9a-f]{64}",
        "catalogue": r"[0-9a-f]{64}",
        "baseline": r"[0-9a-f]{40}",
        "task": r"t_[0-9a-f]+",
        "repository": r"[a-z][a-z0-9-]{0,63}",
    }
    if (
        type(grant["schema"]) is not int
        or grant["schema"] not in {1, 2, 3, 4}
        or any(
            type(grant[key]) is not int or grant[key] <= 0 for key in ("owner", "bot")
        )
        or any(
            not isinstance(grant[key], str) or not re.fullmatch(pattern, grant[key])
            for key, pattern in patterns.items()
        )
        or grant["network"] != "none"
        or grant["check_ids"] != ["python_unittest"]
        or not isinstance(grant["limits"], dict)
        or set(grant["limits"]) != set(LIMITS)
        or any(
            type(grant["limits"][key]) is not int
            or not 1 <= grant["limits"][key] <= ceiling
            for key, ceiling in LIMITS.items()
        )
    ):
        raise ValueError("Invalid coder grant binding or limits.")
    for key in ("read_files", "write_files", "create_files"):
        names = grant[key]
        if not isinstance(names, list) or len(names) > grant["limits"]["files"]:
            raise ValueError("Invalid coder file scope.")
        for name in names:
            selected_path(name)
        if len(set(names)) != len(names):
            raise ValueError("Coder file scopes must be unique.")
    reads, writes, creates = (
        set(grant[key]) for key in ("read_files", "write_files", "create_files")
    )
    if not reads or not writes <= reads or not creates <= reads or writes & creates:
        raise ValueError("Coder write/create scope exceeds read scope.")
    if any(a.startswith(b + "/") for a in reads for b in reads):
        raise ValueError("Coder file scopes overlap directories.")
    path = grant["path"]
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or str(Path(path)) != path
        or path == "/"
    ):
        raise ValueError("Coder repository path must be canonical and absolute.")
    with directory(Path(path)), directory(Path(path) / ".git"):
        pass
    return copy.deepcopy(grant)


def load_grant(path):
    """Open an operator-owned mode-0600, single-link bounded JSON grant."""
    path = private_path(path)
    with directory(path.parent) as parent:
        private_directory(parent)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            regular(stream.fileno(), private=True)
            data = stream.read(32769)
    if len(data) > 32768:
        raise ValueError("Coder grant is too large.")

    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate coder grant fields.")
        return result

    return validate_grant(json.loads(data, object_pairs_hook=unique_fields))


def source_diff(before, after):
    import difflib
    from io import StringIO

    result = []
    for name in sorted(after):
        if name not in before and not after[name]:
            result.append(f"diff --git a/{name} b/{name}\nnew file mode 100644\n")
            continue
        for line in difflib.unified_diff(
            StringIO(before.get(name, b"").decode("utf-8"), newline="\n").readlines(),
            StringIO(after[name].decode("utf-8"), newline="\n").readlines(),
            fromfile="a/" + name if name in before else "/dev/null",
            tofile="b/" + name,
        ):
            result.append(line)
            if not line.endswith("\n"):
                result.append("\n\\ No newline at end of file\n")
    return "".join(result)


def candidate(before, after, scope, *, require_change=True):
    if type(after) is not dict or not before.keys() <= after.keys():
        raise ValueError("Repository candidate lost the committed input.")
    if (
        any(
            type(body) is not str
            or "\x00" in body
            or len(body.encode()) > MAX_FILE_BYTES
            for body in after.values()
        )
        or sum(len(body.encode()) for body in after.values()) > MAX_TOTAL_BYTES
    ):
        raise ValueError("Repository candidate exceeds source limits.")
    changed = sorted(name for name in after if before.get(name) != after[name])
    if (require_change and not changed) or any(
        name not in scope["write" if name in before else "create"] for name in changed
    ):
        raise ValueError("Repository candidate has no authorized change.")
    patch = source_diff(
        {name: content.encode() for name, content in before.items()},
        {name: after[name].encode() for name in changed},
    )
    return changed, patch
