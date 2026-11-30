"""Read retained native board claims and independently verify coder evidence."""

import hashlib
import json
import os
import re
from pathlib import Path

from emuru.projects import board
from emuru.projects.coder.coder_scope import (
    LIMITS,
    load_grant,
    source_diff,
    validate_grant,
)
from emuru.projects.continuation_execution import is_rework
from emuru.projects.scout import digest, git
from emuru.vault import mutations
from emuru.vault.mutations import _read_private, directory, private_directory, regular

CASES = (([], 0), ([1, 2, 3], 6), ([-2, 5], 3), ([0, 0], 0), ([4, 4], 8))

CODER = "emuru-coder"
SCOUT = "emuru-scout"
ACTIVE = {"ready", "running", "blocked", "needs_input", "review"}


def attempt_path(home, grant):
    return Path(home) / "emuru-projects/coder-attempts" / grant["grant_id"]


def _read_json(path, limit=32768):
    from emuru.projects.scout import unique_fields

    return json.loads(_read_private(path, limit), object_pairs_hook=unique_fields)


def check_intent(folder, grant):
    intent = _read_json(folder / "intent.json")
    if (
        not isinstance(intent, dict)
        or type(intent.get("schema")) is not int
        or intent
        != {
            "schema": 1,
            "task": grant["task"],
            "grant_sha256": digest(grant),
            "phase": "intent",
        }
    ):
        raise ValueError("Coder intent schema or binding changed.")
    return intent


def _active_work(kb, db, except_task):
    for card in kb.list_tasks(db, assignee=SCOUT, include_archived=True):
        if card.id != except_task and card.status in ACTIVE:
            return card
    return None


def ensure_idle(home, root, task_id):
    board.require_no_legacy_coder_claim(home, root)
    with board.project_board_readonly(home, root) as (kb, db):
        active = _active_work(kb, db, task_id)
    if active:
        raise ValueError("Another Scout or coder task is active or unresolved.")


def require_resolved_attempts(home, root):
    attempts = Path(home) / "emuru-projects/coder-attempts"
    try:
        with directory(attempts) as parent:
            private_directory(parent)
            entries = os.listdir(parent)
    except FileNotFoundError:
        return set()
    resolved = set()
    with board.project_board_readonly(home, root) as (kb, db):
        for entry in entries:
            if not re.fullmatch(r"[0-9a-f]{32}", entry):
                raise ValueError("Coder attempt identity is invalid.")
            folder = attempts / entry
            intent = check_intent(folder, load_grant(folder / "grant.json"))
            card = kb.get_task(db, intent["task"])
            if card is None or status(kb, db, card, home, root)["status"] not in {
                "tested local result / awaiting owner review",
                "verified",
                "changes_requested",
                "review_rejected",
                "tests_failed",
                "blocked",
                "stopped",
            }:
                raise ValueError("Legacy coder claim remains unresolved.")
            resolved.add(card.id)
    return resolved


def _find_attempt(home, task_id):
    root = Path(home) / "emuru-projects/coder-attempts"
    try:
        with directory(root) as fd:
            private_directory(fd)
            entries = os.listdir(fd)
    except FileNotFoundError:
        return None
    matches = []
    for entry in entries:
        if not re.fullmatch(r"[0-9a-f]{32}", entry):
            continue
        folder = root / entry
        with directory(folder) as fd:
            private_directory(fd)
            intent = check_intent(folder, load_grant(folder / "grant.json"))
        if intent.get("task") == task_id:
            matches.append(folder)
    if len(matches) > 1:
        from emuru.projects.coder.history.coder_rework import selected

        return selected(matches)
    if matches and (
        is_rework(load_grant(matches[0] / "grant.json"))
        or (matches[0] / "rework-intent.json").exists()
    ):
        raise ValueError("Rework intent lineage incomplete; preserve ownership.")
    return matches[0] if matches else None


def verify_review_binding(home, vault, root, task_id, grant):
    """Read the exact retained grant, approved spec and task for review evidence."""
    grant = validate_grant(grant)
    from emuru.projects.continuation_batch import card_matches
    from emuru.projects.continuation_execution import admission_records

    if grant["schema"] in {2, 3, 4} and attempt_path(home, grant).exists():
        from emuru.projects.coder.history.coder_review import check_loop

        check_intent(attempt_path(home, grant), grant)
        check_loop(attempt_path(home, grant), grant)
    if is_rework(grant):
        from emuru.projects.coder.history import coder_rework as rework

        rework.verify_parent_review(home, vault, root, grant)
    if grant["schema"] == 4:
        from emuru.projects.continuation_batch import require_task

        records = admission_records(home)
        if require_task(home, records, grant, review=True, historical=True) is None:
            raise ValueError("Continuation requires retained batch authority.")
    if task_id != grant["task"]:
        raise ValueError("Coder task does not match its grant.")
    preview = mutations.approved_project(
        home,
        vault,
        grant["proposal"],
        grant["owner"],
        grant["bot"],
        readonly=True,
    )
    project = board._digest(
        [
            str(grant["owner"]),
            str(grant["bot"]),
            os.path.abspath(vault),
            preview["path"],
        ]
    )
    if (
        grant["vault"] != digest(os.path.abspath(vault))
        or grant["project"] != project
        or grant["revision"] != preview["after_revision"]
        or grant["approval"] != preview["approval_digest"]
    ):
        raise ValueError("Coder grant approval is stale or mismatched.")
    with board.project_board_readonly(home, root) as (kb, db):
        card = kb.get_task(db, task_id)
        binding = json.loads(card.body) if card else {}
        task = binding.get("task")
        approved_tasks = board.spec_tasks(preview["content"])
        if (
            card is None
            or card.tenant != project
            or card.created_by != "emuru-owner"
            or grant["schema"] not in {2, 3, 4}
            or binding.get("schema") != 1
            or not card_matches(
                home, records if grant["schema"] == 4 else (), grant, card
            )
            or task not in approved_tasks
            or digest(task) != grant["task_digest"]
            or "scout" in binding
            or "coder" in binding
        ):
            raise ValueError("Native task does not match the approved coder grant.")
        return grant


def _processes(folder):
    path = Path(folder) / "processes.jsonl"
    try:
        raw = _read_private(path, 8192)
    except FileNotFoundError:
        return []
    events = [json.loads(line) for line in raw.splitlines()]
    states = {}
    kinds = {}
    for event in events:
        if (
            len(events) > 24
            or set(event) != {"name", "kind", "phase"}
            or not isinstance(event["name"], str)
            or not event["name"].startswith("emuru-coder-")
            or event["kind"] not in {"inference", "check", "gateway", "reviewer"}
            or (event["name"] in kinds and kinds[event["name"]] != event["kind"])
            or event["phase"] not in {"starting", "stopped", "uncertain"}
            or (event["phase"] == "starting" and event["name"] in states)
            or (
                event["phase"] == "stopped"
                and states.get(event["name"]) not in {"starting", "uncertain"}
            )
            or (event["phase"] == "uncertain" and event["name"] not in states)
        ):
            raise ValueError("Coder process ledger is invalid.")
        states[event["name"]] = event["phase"]
        kinds[event["name"]] = event["kind"]
    return events


def launcher_stopped(record):
    """Shared boot/start-time fenced process observation; never PID alone."""
    if (
        set(record) != {"pid", "start_time", "boot_id"}
        or type(record["pid"]) is not int
        or record["pid"] <= 0
        or not isinstance(record["start_time"], str)
        or not record["start_time"].isdigit()
        or not isinstance(record["boot_id"], str)
    ):
        raise ValueError("Coder launcher identity is invalid.")
    if record["boot_id"] != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
        return True
    try:
        state = (
            Path(f"/proc/{record['pid']}/stat").read_text().rsplit(")", 1)[1].split()
        )
    except FileNotFoundError:
        return True
    return state[19] != record["start_time"] or state[0] == "Z"


def _verify_artifact_rows(kb, db, task_id, grant, folder, expected):
    retained = {}
    rows = kb.list_attachments(db, task_id)
    for filename in ("evidence.json", "diff.patch"):
        path = Path(folder) / filename
        data = _read_private(path, grant["limits"]["artifact_bytes"])
        if hashlib.sha256(data).hexdigest() != expected[filename]:
            raise ValueError("Coder attachment content digest changed.")
        matches = [
            item
            for item in rows
            if item.filename == filename
            and item.stored_path == str(path)
            and item.size == len(data)
            and item.uploaded_by == "emuru-coder-runner"
        ]
        if (
            len(matches) != 1
            or _read_private(
                Path(matches[0].stored_path), grant["limits"]["artifact_bytes"]
            )
            != data
        ):
            raise ValueError("Coder attachment identity does not verify.")
        retained[filename] = hashlib.sha256(data).hexdigest()
    return retained


def _status_evidence(folder, task_run):
    data = _read_private(folder / "evidence.json", LIMITS["artifact_bytes"])
    sha = hashlib.sha256(data).hexdigest()
    return verify_evidence(folder, sha, task_run=task_run), sha


def status(kb, db, card, home, root):
    """Project native facts only after reopening the private evidence bytes."""
    try:
        folder = _find_attempt(home, card.id)
    except (OSError, ValueError, TypeError, KeyError):
        return {
            "status": "uncertain",
            "detail": "coder intent or lineage incomplete/incompatible; preserve ownership; no replay",
        }
    if folder is None:
        return {"status": "uncertain", "detail": "coder intent unavailable"}
    grant = load_grant(folder / "grant.json")
    check_intent(folder, grant)
    from emuru.projects import supervisor

    if supervisor.enabled(home):
        from emuru.projects.coder.history.coder_supervised_history import native_status

        return native_status(home, root, grant, card, kb, db)
    return _status(kb, db, card, home, root, folder, grant)


def _status(kb, db, card, home, root, folder, grant):
    if grant["schema"] in {2, 3, 4}:
        from emuru.projects.coder.history.coder_review import status as review_status

        result = review_status(kb, db, card, home, root, grant, folder)
        if result is not None:
            return result
    intent = _read_json(folder / "intent.json")
    if intent.get("grant_sha256") != digest(grant) or intent.get("task") != card.id:
        raise ValueError("Coder intent binding changed.")
    try:
        run = _read_json(folder / "run.json")
    except FileNotFoundError:
        return {
            "status": "uncertain",
            "detail": "claim/run binding incomplete; preserve ownership; operator reconciliation required",
        }
    if (
        set(run) != {"task", "run"}
        or run["task"] != card.id
        or type(run["run"]) is not int
        or run["run"] <= 0
    ):
        raise ValueError("Coder run binding changed.")
    events = _processes(folder)
    process_state = {}
    for event in events:
        process_state[event["name"]] = event["phase"]
    receipt = None
    try:
        receipt = json.loads(card.result) if card.result else None
    except (TypeError, json.JSONDecodeError):
        pass
    if card.status in {"done", "archived"} and isinstance(receipt, dict):
        if not process_state or any(
            phase != "stopped" for phase in process_state.values()
        ):
            raise ValueError("Coder completion process termination is unproven.")
        task_run = {"task": card.id, "run": run["run"]}
        if (
            receipt.get("status") != "tested local result / awaiting owner review"
            or receipt.get("task") != card.id
            or receipt.get("run") != run["run"]
            or receipt.get("grant_id") != grant["grant_id"]
            or receipt.get("grant_sha256") != digest(grant)
        ):
            raise ValueError("Native coder receipt does not match its grant/run.")
        report, evidence_sha = _status_evidence(folder, task_run)
        if (
            report["success"] is not True
            or receipt.get("evidence_sha256") != evidence_sha
            or receipt.get("diff_sha256") != report["diff_sha256"]
            or len(receipt.get("attachments", [])) != 2
        ):
            raise ValueError("Coder completion evidence no longer verifies.")
        retained = _verify_artifact_rows(
            kb,
            db,
            card.id,
            grant,
            folder,
            {
                "evidence.json": evidence_sha,
                "diff.patch": report["diff_sha256"],
            },
        )
        for attachment_id, expected_name in zip(
            receipt["attachments"], ("evidence.json", "diff.patch"), strict=True
        ):
            attachment = kb.get_attachment(db, attachment_id)
            expected_path = str(folder / expected_name)
            expected_data = _read_private(
                folder / expected_name, grant["limits"]["artifact_bytes"]
            )
            if (
                not attachment
                or attachment.task_id != card.id
                or attachment.filename != expected_name
                or attachment.stored_path != expected_path
                or attachment.size != len(expected_data)
                or retained[expected_name] != hashlib.sha256(expected_data).hexdigest()
            ):
                raise ValueError("Coder attachment identity does not verify.")
        return {
            "status": "tested local result / awaiting owner review",
            "evidence": receipt,
        }
    if card.current_run_id != run["run"]:
        # Native blocking closes the run and clears the active pointer.
        latest = kb.latest_run(db, card.id) if card.status == "blocked" else None
        if (
            card.current_run_id is not None
            or latest is None
            or latest.id != run["run"]
            or latest.task_id != card.id
            or latest.profile != CODER
            or latest.status != "blocked"
            or latest.outcome != "blocked"
            or latest.ended_at is None
            or not process_state
            or any(phase != "stopped" for phase in process_state.values())
        ):
            return {"status": "uncertain", "detail": "native run identity changed"}
    if card.status == "running":
        if process_state and all(
            phase == "stopped" for phase in process_state.values()
        ):
            try:
                _status_evidence(folder, {"task": card.id, "run": run["run"]})
            except FileNotFoundError:
                return {"status": "uncertain", "detail": "checked evidence unavailable"}
            return {
                "status": "awaiting reconciliation",
                "run": run["run"],
                "detail": "Historical evidence retained; terminal ownership proof required.",
            }
        return {
            "status": "uncertain",
            "detail": "attempt process state unproven; inspect recorded containers; preserve ownership",
        }
    try:
        report, evidence_sha = _status_evidence(
            folder, {"task": card.id, "run": run["run"]}
        )
        if report.get("success") is False or report.get("failure"):
            retained = _verify_artifact_rows(
                kb,
                db,
                card.id,
                grant,
                folder,
                {
                    "evidence.json": evidence_sha,
                    "diff.patch": report["diff_sha256"],
                },
            )
            return {
                "status": "tests_failed"
                if report.get("failure") == "tests_failed"
                else "blocked",
                "run": run["run"],
                "failure": report.get("failure") or "blocked",
                "evidence": {
                    "evidence_sha256": evidence_sha,
                    "diff_sha256": report["diff_sha256"],
                    **retained,
                },
            }
    except FileNotFoundError:
        pass
    if events and all(phase == "stopped" for phase in process_state.values()):
        return {"status": "blocked", "run": run["run"]}
    return {
        "status": "uncertain",
        "detail": "attempt has no verified terminal evidence",
    }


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
        from emuru.projects.coder.history.coder_rework import lineage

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
        from emuru.projects.coder.history.coder_rework import check_artifacts

        check_artifacts(folder, grant)
    return report
