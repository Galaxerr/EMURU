"""Finite operator allowances on the existing supervisor ledger; no dispatch.

Lock order: dispatcher, native board, supervisor. Controls take only supervisor.
Immutable manifests and all orphan bytes count toward existing metadata capacity.
"""

import hashlib
import json
import os
import re
from pathlib import Path

from emuru.projects import board, continuation, supervisor
from emuru.projects.scout import digest
from emuru.vault import mutations

KINDS = {"batch-allowance", "batch-task", "batch-control"}
SCOPE = (
    "repository",
    "baseline",
    "read_files",
    "write_files",
    "create_files",
    "check_ids",
    "catalogue",
    "limits",
)


def additional(tasks, scout=0):
    """Section 5 maxima, respecting smaller coder grants; artifacts are per loop."""
    from emuru.projects.coder.history import (
        coder_supervised_history as supervisor_reviewer,
    )

    total = dict.fromkeys(supervisor.COUNTERS, 0)
    for task in tasks:
        limits, attempts = task["limits"], task["attempts"]
        coder = {
            **dict.fromkeys(supervisor.COUNTERS, 0),
            "coder_runs": 1,
            "active_seconds": limits["attempt_seconds"],
            "coder_iterations": limits["model_iterations"],
            "checks": limits["check_executions"],
            "output_bytes": limits["total_output_bytes"],
            "artifact_bytes": limits["artifact_bytes"],
        }
        # Keep stage formulas in agreement with actual admission; review is fixed.
        review = supervisor_reviewer.review_allowance()
        for k in total:
            total[k] += attempts * (coder[k] + review[k])
        total["artifact_bytes"] += 17 * 1024**2 - attempts * limits["artifact_bytes"]
    total["scout_runs"] += scout
    total["active_seconds"] += 120 * scout
    total["artifact_bytes"] += 65536 * scout
    return total


def latest(records, project):
    return next(
        (
            r
            for r in reversed(records)
            if r["kind"] == "batch-allowance" and r["project"] == project
        ),
        None,
    )


def state(records, allowance):
    result = "unrestricted"
    for r in records:
        if r["kind"] == "batch-control" and r["allowance"] == allowance["generation"]:
            if result == "revoked":
                raise ValueError("Revoked batch history cannot change.")
            result = {"hold": "held", "continue": "unrestricted", "cancel": "revoked"}[
                r["action"]
            ]
    return result


def memberships(records, task):
    return [r for r in records if r["kind"] == "batch-task" and r["task"] == task]


def control_state(records, task):
    values = [
        state(records, records[r["allowance"] - 1]) for r in memberships(records, task)
    ]
    return (
        "revoked"
        if "revoked" in values
        else "held"
        if "held" in values
        else "unrestricted"
    )


def project_limits(records, project):
    from emuru.projects.supervisor_scout import PROJECT_LIMITS

    current = latest(records, project)
    return current["ceilings"] if current else PROJECT_LIMITS


def validate_record(value, records):
    common = {"schema", "kind", "generation", "previous", "project"}
    fields = {
        "batch-allowance": {
            "manifest",
            "binding_digest",
            "preview",
            "previous_allowance",
            "ceilings",
            "approval",
            "authority",
            "identity",
            "boot_id",
            "started_ns",
            "deadline_ns",
            "task_count",
        },
        "batch-task": {
            "allowance",
            "task",
            "logical_key",
            "contract_digest",
            "scope",
            "attempts",
        },
        "batch-control": {
            "allowance",
            "action",
            "request",
            "text_hash",
            "token",
            "response",
        },
    }
    kind = value["kind"]
    if value.get("schema") != 2 or set(value) != common | fields[kind]:
        raise ValueError("Invalid batch record; preserve newest state.")
    if kind == "batch-allowance":
        previous = latest(records, value["project"])
        if value["previous_allowance"] != (previous["manifest"] if previous else None):
            raise ValueError("Batch previous allowance changed.")
        if (
            not isinstance(value["ceilings"], dict)
            or set(value["ceilings"]) != set(supervisor.COUNTERS)
            or any(type(v) is not int or v < 0 for v in value["ceilings"].values())
            or type(value["task_count"]) is not int
            or not 1 <= value["task_count"] <= 20
            or any(type(value[k]) is not int for k in ("started_ns", "deadline_ns"))
            or not 0
            <= value["started_ns"]
            < value["deadline_ns"]
            <= value["started_ns"] + 86400 * 10**9
            or not isinstance(value["boot_id"], str)
            or not value["boot_id"]
            or not isinstance(value["authority"], dict)
            or set(value["authority"])
            != {"owner", "bot", "vault", "proposal", "revision", "approval"}
            or any(
                type(value["authority"][k]) is not int or value["authority"][k] <= 0
                for k in ("owner", "bot")
            )
            or not isinstance(value["authority"]["vault"], str)
            or not Path(value["authority"]["vault"]).is_absolute()
            or not isinstance(value["identity"], dict)
        ):
            raise ValueError("Invalid batch allowance authority or ceilings.")
        identity, authority = value["identity"], value["authority"]
        if (
            set(identity) != {"source", "image", "pin", "native", "schema"}
            or type(identity.get("schema")) is not int
            or identity["schema"] != 1
            or any(
                not isinstance(identity[k], str) or not re.fullmatch(p, identity[k])
                for k, p in (
                    ("source", "[0-9a-f]{64}"),
                    ("image", "sha256:[0-9a-f]{64}"),
                    ("pin", "[0-9a-f]{40}"),
                    ("native", "[0-9a-f]{64}"),
                )
            )
            or any(
                not isinstance(authority[k], str) or not re.fullmatch(p, authority[k])
                for k, p in (
                    ("proposal", "[0-9a-f]{32}"),
                    ("revision", "[0-9a-f]{64}"),
                    ("approval", "[0-9a-f]{64}"),
                )
            )
            or authority["vault"] != os.path.abspath(authority["vault"])
        ):
            raise ValueError("Invalid batch execution identity or owner authority.")
        for k in ("manifest", "binding_digest", "preview", "approval"):
            if not isinstance(value[k], str) or not re.fullmatch(
                "[0-9a-f]{64}", value[k]
            ):
                raise ValueError("Invalid batch digest.")
        if any(
            r["kind"] == kind and r["manifest"] == value["manifest"] for r in records
        ):
            raise ValueError("Duplicate batch allowance.")
    else:
        if type(value["allowance"]) is not int or not 1 <= value["allowance"] <= len(
            records
        ):
            raise ValueError("Missing batch allowance.")
        allowance = records[value["allowance"] - 1]
        if (
            allowance["kind"] != "batch-allowance"
            or allowance["project"] != value["project"]
        ):
            raise ValueError("Cross-project batch record.")
        if kind == "batch-task":
            if (
                type(value["attempts"]) is not int
                or value["attempts"] not in (1, 2)
                or not isinstance(value["logical_key"], str)
                or not re.fullmatch("[A-Za-z0-9-]{1,200}", value["logical_key"])
                or any(
                    not isinstance(value[k], str)
                    or not re.fullmatch("[0-9a-f]{64}", value[k])
                    for k in ("contract_digest", "scope")
                )
                or any(
                    r["kind"] == kind
                    and r["allowance"] == value["allowance"]
                    and r["task"] == value["task"]
                    for r in records
                )
            ):
                raise ValueError("Invalid or duplicate batch task.")
        elif (
            value["action"] not in {"hold", "continue", "cancel"}
            or any(
                not isinstance(value[k], str) or not re.fullmatch(p, value[k])
                for k, p in (
                    ("request", "[0-9a-f]{32}"),
                    ("text_hash", "[0-9a-f]{64}"),
                    ("token", "[0-9a-f]{64}"),
                )
            )
            or not isinstance(value["response"], str)
            or len(value["response"]) > 3500
            or state(records, allowance) == "revoked"
        ):
            raise ValueError("Invalid batch control.")


def _payload(home, allowance):
    report = continuation._manifest(home, identity=allowance["preview"])
    if (
        digest(report["manifest"]) != allowance["manifest"]
        or report["digest"] != allowance["approval"]
        or digest({k: v for k, v in report.items() if k != "digest"})
        != report["digest"]
    ):
        raise ValueError("Immutable batch manifest/preview identity changed.")
    return {"manifest": report["manifest"], "preview": report}


def _consumed(records, project, task=None):
    total = dict.fromkeys(supervisor.COUNTERS, 0)
    for r in records:
        if (
            r["kind"] in {"stage", "coder-stage", "reviewer-stage"}
            and r["phase"] == "admitted"
            and r["project"] == project
            and (task is None or r["task"] == task and r["kind"] != "stage")
        ):
            for k in total:
                total[k] += r["reserved"][k]
    return total


def _retry_records(home, parent, size, marker, matches):
    """Only the exact explicit action may publish its one interrupted marker."""
    try:
        return supervisor._records(parent, size, marker)
    except ValueError:
        names = sorted(
            n for n in os.listdir(parent) if re.fullmatch(r"[0-9]{8}\.json", n)
        )
        if len(names) != marker["generation"] + 1:
            raise
        newest, _ = supervisor._read(parent, names[-1])
        if newest.get("kind") not in KINDS:
            raise
        candidate = {
            **marker,
            "generation": newest.get("generation"),
            "head": digest(newest),
        }
        records, size = supervisor._records(parent, size, candidate)
        allowance = (
            newest
            if newest["kind"] == "batch-allowance"
            else records[newest["allowance"] - 1]
        )
        payload = _payload(home, allowance)
        if not matches(newest, allowance, payload):
            raise ValueError(
                "Interrupted batch publication requires its exact original action."
            ) from None
        supervisor._publish_marker(Path(home) / "emuru-projects", candidate)
        return records, size


def verified_completion(home, vault, root, kb, db, card):
    """Reopen the immutable review and matching terminal native receipt."""
    from emuru.projects.coder.coder_scope import load_grant
    from emuru.projects.coder.history import coder_history as coder_board
    from emuru.projects.coder.history import coder_review as reviewer

    if card.status not in {"done", "archived"}:
        return False
    try:
        folder = coder_board._find_attempt(home, card.id)
        if folder is None:
            return False
        receipt = reviewer.verify(
            home,
            vault,
            root,
            card.id,
            load_grant(folder / "grant.json"),
            folder,
            kb,
            db,
            historical=True,
        )
        native = kb.get_run(db, receipt["run"])
        return (
            receipt["status"] == "verified"
            and native is not None
            and native.task_id == card.id
            and native.outcome == "completed"
            and native.ended_at is not None
            and json.loads(card.result or "null") == receipt
        )
    except (OSError, ValueError, TypeError, KeyError):
        return False


def require_task(
    home, records, grant, *, review=False, admitted=False, historical=False
):
    """Reopen the exact enrollment and execution scope without claiming work."""
    tasks = memberships(records, grant["task"])
    if not tasks:
        if any(
            r["kind"] == "batch-allowance" and r["project"] == grant["project"]
            for r in records
        ):
            raise ValueError("Task absent from approved batch.")
        return None
    if historical and grant["schema"] == 4:
        tasks = [
            t
            for t in tasks
            if records[t["allowance"] - 1]["manifest"] == grant["continuation"]["batch"]
        ]
        if not tasks:
            raise ValueError("Historical continuation batch unavailable.")
    task = tasks[-1]
    allowance = records[task["allowance"] - 1]
    if not historical and (
        (
            control_state(records, grant["task"]) == "revoked"
            or not admitted
            and control_state(records, grant["task"]) == "held"
        )
        or allowance["boot_id"] != supervisor.boot_id()
        or supervisor.time.monotonic_ns() >= allowance["deadline_ns"]
    ):
        raise ValueError("Batch held, revoked or expired; no stage admitted.")
    if (
        len(
            [
                r
                for r in records
                if r["kind"] == "batch-task"
                and r["allowance"] == allowance["generation"]
            ]
        )
        != allowance["task_count"]
    ):
        raise ValueError("Incomplete batch enrollment; explicit retry required.")
    payload = _payload(home, allowance)
    entry = next(
        t for t in payload["manifest"]["tasks"] if t["native_task"] == grant["task"]
    )
    if not historical and allowance["identity"] != supervisor.identity(
        Path(__file__).resolve().parents[3], allowance["identity"]["image"]
    ):
        raise ValueError("Batch source/image identity changed.")
    if (
        grant["path"] != payload["preview"]["repository_path"]
        or any(grant[k] != entry[k] for k in SCOPE if k != "limits")
        or any(grant["limits"][k] > entry["limits"][k] for k in entry["limits"])
    ):
        raise ValueError("Grant exceeds batch task scope.")
    if (
        any(
            grant[k] != allowance["authority"][k]
            for k in ("owner", "bot", "proposal", "revision", "approval")
        )
        or digest(allowance["authority"]["vault"]) != grant["vault"]
    ):
        raise ValueError("Grant batch authority changed.")
    count = sum(
        r["kind"] == ("reviewer-stage" if review else "coder-stage")
        and r.get("phase") == "admitted"
        and r["task"] == grant["task"]
        and r["grant_sha256"] != digest(grant)
        for r in records
    )
    if not historical and count >= task["attempts"]:
        raise ValueError("Batch task attempt cap exhausted; no third attempt.")
    from emuru.projects.spec import task_contracts

    approved = mutations.approved_project(
        home,
        Path(allowance["authority"]["vault"]),
        grant["proposal"],
        grant["owner"],
        grant["bot"],
        readonly=True,
    )
    binding_records = records[: allowance["generation"] - 1] if historical else records
    completed_intents = {
        r["intent"]
        for r in binding_records
        if r["kind"] == "binding-complete" and r["project"] == grant["project"]
    }
    bindings = {
        r["logical_key"]: r
        for r in binding_records
        if r["kind"] == "task-binding"
        and r["project"] == grant["project"]
        and r["intent"] in completed_intents
    }
    with board.project_board_readonly(home, Path(__file__).resolve().parents[3]) as (
        kb,
        db,
    ):
        if grant["schema"] != 4 and kb.parent_ids(db, grant["task"]):
            raise ValueError(
                "Batch native dependencies changed; successor execution unavailable."
            )
        label_keys = {
            json.loads(kb.get_task(db, r["task"]).body)["task"]["id"]: key
            for key, r in bindings.items()
        }
    contracts = task_contracts(approved["content"], logical_keys=label_keys)
    contract = next(
        (v for v in contracts.values() if v["logical_key"] == entry["logical_key"]),
        None,
    )
    if (
        contract is None
        or contract["contract_digest"] != entry["contract_digest"]
        or (grant["schema"] != 4 and contract["contract"]["dependencies"])
    ):
        raise ValueError("Continuation successor requires schema-4 implementation.")
    if grant["schema"] == 4:
        from emuru.projects.continuation_execution import verify_binding

        verify_binding(
            home,
            Path(__file__).resolve().parents[3],
            grant,
            contracts,
            bindings,
            allowance,
            records,
        )
    return allowance


def card_matches(home, records, grant, card):
    """Match the immutable native body or its exact completed schema-4 alias."""
    binding = json.loads(card.body)
    if all(binding.get(k) == grant[k] for k in ("proposal", "revision", "approval")):
        return True
    if grant["schema"] != 4:
        return False
    for member in memberships(records, grant["task"]):
        allowance = records[member["allowance"] - 1]
        if allowance["manifest"] != grant["continuation"]["batch"]:
            continue
        complete = next(
            r
            for r in records[: allowance["generation"] - 1]
            if r["kind"] == "binding-complete"
            and r["project"] == grant["project"]
            and r["binding_digest"] == allowance["binding_digest"]
        )
        intent = records[complete["intent"] - 1]
        if any(intent[k] != grant[k] for k in ("proposal", "revision", "approval")):
            return False
        plan = continuation._manifest(home, identity=intent["manifest"])
        return any(
            item["native_task"] == card.id
            and item["key"] == card.idempotency_key
            and item["contract_digest"] == grant["continuation"]["contract"]
            and item["body_digest"] == digest(binding)
            for item in plan["mappings"].values()
        )
    return False


def enrollment_card_matches(home, records, enrollment, card):
    """Use the exact batch at enrollment time for task controls and status."""
    if card.tenant != enrollment["project"] or card.id != enrollment["task"]:
        return False
    authority = enrollment.get("authority")
    if authority is None:
        return json.loads(card.body).get("proposal") == enrollment["proposal"]
    grant = {
        "schema": 1,
        "project": enrollment["project"],
        "task": enrollment["task"],
        "proposal": enrollment["proposal"],
        "revision": authority["revision"],
        "approval": authority["approval"],
    }
    prefix = records[: enrollment["generation"] - 1]
    members = memberships(prefix, card.id)
    if enrollment["stage"] == "coder" and members:
        member = members[-1]
        grant.update(
            schema=4,
            continuation={
                "batch": prefix[member["allowance"] - 1]["manifest"],
                "contract": member["contract_digest"],
            },
        )
    return card_matches(home, prefix, grant, card)


def token(records, allowance):
    relevant = [
        r
        for r in records
        if r["generation"] == allowance["generation"]
        or r.get("allowance") == allowance["generation"]
        or r.get("project") == allowance["project"]
        and r["kind"] == "batch-allowance"
    ]
    return digest(
        [
            allowance["manifest"],
            allowance["authority"],
            max(r["generation"] for r in relevant),
        ]
    )


def projection(records, project):
    allowance = latest(records, project)
    if allowance is None:
        return None
    consumed = _consumed(records, project)
    return {
        "digest": allowance["manifest"],
        "control": state(records, allowance),
        "token": token(records, allowance),
        "deadline_ns": allowance["deadline_ns"],
        "expired": allowance["boot_id"] != supervisor.boot_id()
        or supervisor.time.monotonic_ns() >= allowance["deadline_ns"],
        "consumed": consumed,
        "remaining": {k: allowance["ceilings"][k] - consumed[k] for k in consumed},
    }


def _continue_proof(home, root, batch_digest):
    """Slow process/evidence inspection stays outside the admission fence."""
    from emuru.projects.supervisor_scout import projection, unresolved

    with supervisor._locked(home) as (parent, size, marker):
        records, _ = supervisor._records(parent, size, marker)
    head = digest(records[-1]) if records else None
    if not unresolved(records):
        return head
    allowance = next(
        (
            r
            for r in records
            if r["kind"] == "batch-allowance" and r["manifest"] == batch_digest
        ),
        None,
    )
    if allowance is None:
        return None
    selected = {
        r["task"]
        for r in records
        if r["kind"] == "batch-task" and r["allowance"] == allowance["generation"]
    }
    active = {
        r["enrollment"]
        for r in records
        if r["kind"] in {"stage", "coder-stage", "reviewer-stage"}
        and r.get("phase") == "admitted"
    }
    for generation in active:
        enrollment = records[generation - 1]
        if enrollment["task"] not in selected:
            return None
        if (
            enrollment["stage"] == "coder"
            or projection(home, root, records, enrollment).get("execution")
            != "finished"
        ):
            return None
    return head


def owner_control(home, vault, root, text, owner, bot, request, uid):
    """Called only after the existing private owner/queue admission proof."""
    from emuru.projects.supervisor_controls import CONTROL_REPLIES
    from emuru.telegram.queue import control_receipt

    fields = text.split()
    if (
        len(fields) != 4
        or fields[1] not in {"batch-hold", "batch-continue", "batch-cancel"}
        or any(not re.fullmatch("[0-9a-f]{64}", v) for v in fields[2:])
    ):
        raise ValueError(
            "Use /project batch-hold|batch-continue|batch-cancel <batch-digest> <control-token>."
        )
    action = fields[1][6:]
    proof = _continue_proof(home, root, fields[2]) if action == "continue" else None
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = _retry_records(
            home,
            parent,
            size,
            marker,
            lambda newest, allowance, payload: (
                newest["kind"] == "batch-control"
                and newest["request"] == request
                and newest["text_hash"] == hashlib.sha256(text.encode()).hexdigest()
                and allowance["authority"]["owner"] == owner
                and allowance["authority"]["bot"] == bot
                and allowance["authority"]["vault"] == os.path.abspath(vault)
            ),
        )
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        existing = next(
            (
                r
                for r in records
                if r["kind"] in {"batch-control", "control", "control-receipt"}
                and r["request"] == request
            ),
            None,
        )
        if existing:
            if existing["text_hash"] != text_hash:
                raise ValueError("Conflicting batch control request bytes.")
            return existing["response"]
        allowance = next(
            (
                r
                for r in records
                if r["kind"] == "batch-allowance" and r["manifest"] == fields[2]
            ),
            None,
        )
        if allowance is None or any(
            allowance["authority"][k] != v
            for k, v in (
                ("owner", owner),
                ("bot", bot),
                ("vault", os.path.abspath(vault)),
            )
        ):
            raise ValueError("Exact owner/bot/vault batch authority required.")
        if token(records, allowance) != fields[3]:
            raise ValueError("Stale batch control token; inspect again.")
        current = state(records, allowance)
        if current == "revoked" or action == "hold" and current == "held":
            from emuru.projects.supervisor_controls import _retain_outcome

            response = (
                "revoked; no further authorized stage."
                if current == "revoked"
                else CONTROL_REPLIES["hold"]
            )
            return _retain_outcome(
                home, request, text_hash, response, locked=(records, size)
            )
        if action == "continue":
            from emuru.projects.supervisor_lifecycle import require_admission
            from emuru.projects.supervisor_scout import unresolved

            require_admission(records)
            if (
                current != "held"
                or allowance["boot_id"] != supervisor.boot_id()
                or supervisor.time.monotonic_ns() >= allowance["deadline_ns"]
                or allowance["identity"]
                != supervisor.identity(root, allowance["identity"]["image"])
            ):
                raise ValueError(
                    "Continue requires held, unchanged, unexpired and unrevoked batch."
                )
            if unresolved(records) and proof != digest(records[-1]):
                raise ValueError(
                    "Active or uncertain stage requires unchanged stop/outcome proof before batch continue."
                )
            authority = allowance["authority"]
            preview = mutations.approved_project(
                home, vault, authority["proposal"], owner, bot, readonly=True
            )
            if (
                not preview["current"]
                or preview["after_revision"] != authority["revision"]
                or preview["approval_digest"] != authority["approval"]
            ):
                raise ValueError("Batch project approval changed.")
        value = {
            "kind": "batch-control",
            "project": allowance["project"],
            "allowance": allowance["generation"],
            "action": action,
            "request": request,
            "text_hash": text_hash,
            "token": fields[3],
            "response": CONTROL_REPLIES[action],
        }
        supervisor._append(
            Path(home) / "emuru-projects/supervisor",
            records,
            size,
            value,
            emergency=action != "continue",
        )
        return control_receipt(
            Path(home) / "emuru-telegram/queue.sqlite3",
            bot,
            uid,
            request,
            text_hash,
            response=value["response"],
        )


def require_scout(home, records, project, task, policy):
    allowances = [
        r for r in records if r["kind"] == "batch-allowance" and r["project"] == project
    ]
    if not allowances:
        return None
    allowance = next(
        (r for r in allowances if _payload(home, r)["manifest"]["scout"]),
        None,
    )
    if allowance is None:
        legacy = next(
            (
                r
                for r in records
                if r["kind"] == "enrollment"
                and r["stage"] == "scout"
                and r["project"] == project
                and r["task"] == task
                and r["generation"] < allowances[0]["generation"]
                and r["grant_sha256"] == digest(policy)
            ),
            None,
        )
        if legacy is None:
            raise ValueError("Current unrestricted batch Scout slot required.")
        # The existing enrollment retains its own scope/deadline; batch restrictions still win.
        if not memberships(records, task):
            return None
        allowance = records[memberships(records, task)[-1]["allowance"] - 1]
    if (
        allowance is None
        or state(records, allowance) != "unrestricted"
        or control_state(records, task) != "unrestricted"
        or allowance["boot_id"] != supervisor.boot_id()
        or supervisor.time.monotonic_ns() >= allowance["deadline_ns"]
    ):
        raise ValueError("Current unrestricted batch Scout slot required.")
    if not any(
        r["kind"] == "batch-task"
        and r["allowance"] == allowance["generation"]
        and r["task"] == task
        for r in records
    ):
        raise ValueError("Scout task is outside its approved batch.")
    members = [
        r
        for r in records
        if r["kind"] == "batch-task" and r["allowance"] == allowance["generation"]
    ]
    payload = _payload(home, allowance)
    entry = next(t for t in payload["manifest"]["tasks"] if t["native_task"] == task)
    if (
        len(members) != allowance["task_count"]
        or policy["path"] != payload["preview"]["repository_path"]
        or any(policy[k] != entry[k] for k in ("repository", "baseline"))
        or not set(policy["files"]) <= set(entry["read_files"])
    ):
        raise ValueError("Incomplete batch or Scout scope exceeds approved selection.")
    if _consumed(records, project)["scout_runs"]:
        raise ValueError("A second Scout is forbidden.")
    return allowance
