"""Verification of retained coder evidence and bounded private files."""

import hashlib
import json
import os
from pathlib import Path

from emuru.projects.coder import LIMITS, source_diff, validate_grant
from emuru.projects.coder_sandbox import CASES
from emuru.projects.continuation_execution import is_rework
from emuru.projects.scout import digest, git
from emuru.vault.mutations import directory, regular


def _read_private(path, limit):
    path = Path(path)
    with directory(path.parent) as parent:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            regular(stream.fileno(), private=True)
            value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("Qualification artifact limit exceeded.")
    return value


def _tree_matches(folder, manifest, *, frozen):
    found = set()
    contents = {}
    for root, dirs, files in os.walk(folder, followlinks=False):
        for name in dirs + files:
            if (Path(root) / name).is_symlink():
                raise ValueError("Qualification evidence contains a symlink.")
        found.update(str((Path(root) / name).relative_to(folder)) for name in files)
    if found != set(manifest):
        raise ValueError("Qualification evidence file scope changed.")
    for name, item in manifest.items():
        path = folder / name
        with directory(path.parent) as parent:
            fd = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            with os.fdopen(fd, "rb") as stream:
                regular(stream.fileno())
                info = os.fstat(stream.fileno())
                data = stream.read(item["size"] + 1)
        mode = 0o444 if frozen else item["mode"]
        if (
            info.st_uid != os.getuid()
            or info.st_mode & 0o7777 != mode
            or len(data) != item["size"]
            or hashlib.sha256(data).hexdigest() != item["sha256"]
        ):
            raise ValueError("Qualification checked bytes or modes changed.")
        contents[name] = data
    return contents


def _artifact_size(folder):
    total = 0
    for root, dirs, files in os.walk(folder, followlinks=False):
        if any((Path(root) / name).is_symlink() for name in dirs):
            raise ValueError("Qualification artifact directory is a symlink.")
        with directory(Path(root)) as parent:
            for name in files:
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
                )
                with os.fdopen(fd, "rb") as stream:
                    regular(stream.fileno())
                    info = os.fstat(stream.fileno())
                    if info.st_uid != os.getuid():
                        raise ValueError("Qualification artifact owner changed.")
                    total += info.st_size
    return total


def _accepted(result):
    if result.get("success") is not True or result.get("case_count") != len(CASES):
        return False
    cases = result.get("cases", [])
    if len(cases) != len(CASES):
        return False
    for record, (prices, expected) in zip(cases, CASES, strict=True):
        if (
            record.get("input") != prices
            or record.get("expected") != expected
            or record.get("host_call_returned") is not True
            or record.get("accepted") is not True
            or record.get("returned_type") != "int"
            or type(record.get("value")) is not int
            or record["value"] != expected
        ):
            return False
    observation = result.get("host_observation")
    if (
        not isinstance(observation, dict)
        or observation.get("stopped") is not True
        or not observation.get("confinement")
    ):
        return False
    developer = result.get("developer_tests")
    return developer is None or (
        isinstance(developer, dict)
        and developer.get("exit_code") == 0
        and developer.get("completion_verified") is False
    )


def verify_evidence(folder, expected_digest, *, task_run=None):
    """Reopen actual source/check artifacts independently of native/model success."""
    folder = Path(folder)
    data = _read_private(folder / "evidence.json", LIMITS["artifact_bytes"])
    if hashlib.sha256(data).hexdigest() != expected_digest:
        raise ValueError("Qualification evidence digest changed.")
    report = json.loads(data)
    if task_run is None:
        if (
            report.get("qualification_only") is not True
            or report.get("native_task_run") is not None
        ):
            raise ValueError("Live task evidence needs its native run binding.")
    elif (
        report.get("qualification_only") is not False
        or report.get("native_task_run") != task_run
    ):
        raise ValueError("Coder evidence does not match its native task run.")
    grant_data = _read_private(folder / "grant.json", 32768)
    grant = validate_grant(json.loads(grant_data))
    if _artifact_size(folder) > grant["limits"]["artifact_bytes"]:
        raise ValueError("Qualification artifact budget exceeded.")
    if digest(grant) != report["grant_sha256"]:
        raise ValueError("Historical evidence grant binding changed.")
    if task_run is not None:
        from emuru.projects.coder_board import check_intent

        check_intent(folder, grant)
    if grant["schema"] == 4 and report.get("continuation") != grant["continuation"]:
        raise ValueError("Continuation evidence identity changed.")
    trees = {}
    for key, subfolder in (
        ("initial_manifest", "initial-source"),
        ("final_manifest", "final-source"),
    ):
        trees[key] = _tree_matches(folder / subfolder, report[key], frozen=True)
    _tree_matches(folder / "source", report["final_manifest"], frozen=False)
    initial, final = report["initial_manifest"], report["final_manifest"]
    original = trees["initial_manifest"]
    if is_rework(grant):
        from emuru.projects.rework import lineage

        previous, _, parent_report, _ = lineage(folder, grant)
        if (
            initial != parent_report["final_manifest"]
            or report.get("parent") != grant["rework"]
        ):
            raise ValueError("Rework initial manifest differs from parent final bytes.")
        original = _tree_matches(
            previous / "initial-source", parent_report["initial_manifest"], frozen=True
        )
    elif grant["schema"] == 4:
        from emuru.projects.continuation_execution import inputs, manifest

        composed = inputs(folder, grant)
        if initial != manifest(composed):
            raise ValueError("Continuation initial manifest changed.")
    else:
        for name, data in original.items():
            row = git(
                Path(grant["path"]), "ls-tree", "-z", grant["baseline"], "--", name
            )
            fields = row.split(b"\t", 1)[0].decode().split() if row else []
            if (
                len(fields) != 3
                or fields[:2] not in (["100644", "blob"], ["100755", "blob"])
                or int(fields[0][-3:], 8) != initial[name]["mode"]
                or git(Path(grant["path"]), "cat-file", "blob", fields[2]) != data
            ):
                raise ValueError(
                    "Qualification initial manifest differs from committed baseline."
                )
    changed = sorted(
        name for name in final if trees["final_manifest"][name] != original.get(name)
    )
    if (
        (
            grant["schema"] != 4
            and not is_rework(grant)
            and set(initial) != set(grant["read_files"]) - set(grant["create_files"])
        )
        or not set(initial) <= set(final) <= set(grant["read_files"])
        or not set(changed) <= set(grant["write_files"] + grant["create_files"])
        or report["changed_files"] != changed
        or report["source_head"] != grant["baseline"]
        or any(item["mode"] not in {0o644, 0o755} for item in initial.values())
        or any(
            item["mode"] != initial.get(name, {"mode": 0o644})["mode"]
            for name, item in final.items()
        )
    ):
        raise ValueError("Qualification artifact scope or metadata changed.")
    patch = _read_private(folder / "diff.patch", grant["limits"]["artifact_bytes"])
    if (
        hashlib.sha256(patch).hexdigest() != report["diff_sha256"]
        or patch != source_diff(original, trees["final_manifest"]).encode()
    ):
        raise ValueError("Qualification diff changed.")
    if (
        git(Path(grant["path"]), "rev-parse", "HEAD").decode().strip()
        != report["source_head"]
    ):
        raise ValueError("Qualification source baseline changed.")
    checks = report["checks"]
    verified = (
        not report.get("failure")
        and all(_accepted(check["result"]) for check in checks)
        and bool(report["changed_files"])
        and (not is_rework(grant) or final != initial)
        and report["native"].get("success") is True
        and bool(checks)
        and checks[-1]["snapshot_sha256"] == digest(report["final_manifest"])
        and _accepted(checks[-1]["result"])
        and not report["missing_checks"]
    )
    if report["success"] is not verified:
        raise ValueError(
            "Qualification success is not supported by independent evidence."
        )
    if is_rework(grant):
        from emuru.projects.rework import check_artifacts

        check_artifacts(folder, grant)
    return report
