"""Live task authorization at the native board boundary."""

import hashlib
import json
import os
import re
from pathlib import Path

from emuru.projects import board
from emuru.projects.coder import load_grant, validate_grant
from emuru.projects.coder_runtime import (
    LIMITS,
    _read_private,
    verify_evidence,
)
from emuru.projects.continuation_execution import is_rework
from emuru.projects.scout import digest
from emuru.vault import mutations
from emuru.vault.mutations import directory, private_directory

CODER = "emuru-coder"
SCOUT = "emuru-scout"
ACTIVE = {"ready", "running", "blocked", "needs_input", "review"}


def attempt_path(home, grant):
    return Path(home) / "emuru-projects/coder-attempts" / grant["grant_id"]


def _write_new(folder, name, data):
    with directory(folder) as parent:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parent)


def _read_json(path, limit=32768):
    from emuru.projects.reviewer import unique_fields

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
        from emuru.projects.rework import selected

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
        from emuru.projects.reviewer import check_loop

        check_intent(attempt_path(home, grant), grant)
        check_loop(attempt_path(home, grant), grant)
    if is_rework(grant):
        from emuru.projects import rework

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
        from emuru.projects.supervisor_coder import native_status

        return native_status(home, root, grant, card, kb, db)
    return _status(kb, db, card, home, root, folder, grant)


def _status(kb, db, card, home, root, folder, grant):
    if grant["schema"] in {2, 3, 4}:
        from emuru.projects.reviewer import status as review_status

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
