"""Read and validate retained supervised coder and reviewer receipts."""

import hashlib
import re
from pathlib import Path

from emuru.projects import supervisor
from emuru.projects.coder.coder_scope import validate_grant
from emuru.projects.coder.history import coder_history as coder_board
from emuru.projects.coder.history import coder_review as reviewer
from emuru.projects.scout import digest, encoded
from emuru.projects.supervisor_controls import control_state
from emuru.projects.supervisor_scout import (
    PROJECT_LIMITS,
)

MAX_EVENTS = 384
STOP_EVENTS = 96
# Covers one unwind of three active containers/two networks; removed IDs stay removed.
EVENT_BYTES = 1024
METADATA_RESERVATION = MAX_EVENTS * EVENT_BYTES


def allowance(grant):
    limits = validate_grant(grant)["limits"]
    return {
        **dict.fromkeys(supervisor.COUNTERS, 0),
        "coder_runs": 1,
        "active_seconds": limits["attempt_seconds"],
        "coder_iterations": limits["model_iterations"],
        "checks": limits["check_executions"],
        "output_bytes": limits["total_output_bytes"],
        "artifact_bytes": limits["artifact_bytes"],
    }


def validate_record(value, records):
    common = {
        "schema",
        "generation",
        "previous",
        "kind",
        "project",
        "task",
        "enrollment",
        "phase",
    }
    review = value["kind"] == "reviewer-stage"
    if len(encoded(value)) > EVENT_BYTES:
        raise ValueError("Coder lifecycle receipt capacity exhausted.")
    if value.get("phase") != "admitted":
        return validate_event(value, records, common)
    if set(value) != common | {
        "grant_sha256",
        "reserved",
        "started_ns",
        "deadline_ns",
        "launcher",
        "image",
    }:
        raise ValueError("Unsupported coder lifecycle record.")
    from emuru.projects.supervisor_scout import _valid_process

    enrollment = next(
        (
            r
            for r in records
            if r["kind"] == "enrollment" and r["generation"] == value["enrollment"]
        ),
        None,
    )
    if (
        enrollment is None
        or enrollment["stage"] != "coder"
        or any(enrollment[k] != value[k] for k in ("project", "task", "grant_sha256"))
        or value["image"] != enrollment["identity"]["image"]
        or not _valid_process(value["launcher"])
        or any(type(value[k]) is not int for k in ("started_ns", "deadline_ns"))
        or not 0
        < value["deadline_ns"] - value["started_ns"]
        <= (300 if review else 600) * 10**9
        or not isinstance(value["reserved"], dict)
        or set(value["reserved"]) != set(supervisor.COUNTERS)
        or any(
            type(v) is not int or not 0 <= v <= PROJECT_LIMITS[k]
            for k, v in value["reserved"].items()
        )
        or value["reserved"]["reviewer_runs" if review else "coder_runs"] != 1
        or any(
            value["reserved"][k]
            for k in (
                (
                    "coder_runs",
                    "scout_runs",
                    "coder_iterations",
                    "checks",
                    "artifact_bytes",
                )
                if review
                else ("reviewer_runs", "scout_runs", "reviewer_iterations")
            )
        )
        or value["reserved"]["active_seconds"] * 10**9
        != value["deadline_ns"] - value["started_ns"]
    ):
        raise ValueError("Coder reservation or enrollment binding invalid.")
    if review:
        if value["reserved"] != review_allowance():
            raise ValueError("Reviewer reservation changed.")
        return
    from emuru.projects.coder.coder_scope import LIMITS

    for counter, limit in (
        ("coder_iterations", "model_iterations"),
        ("checks", "check_executions"),
        ("output_bytes", "total_output_bytes"),
        ("artifact_bytes", "artifact_bytes"),
    ):
        if not 1 <= value["reserved"][counter] <= LIMITS[limit]:
            raise ValueError("Coder per-stage reservation exceeds approved ceiling.")


def validate_event(value, records, common):
    from emuru.projects.supervisor_scout import _valid_process

    extensions = {
        "claim-started": set(),
        "claimed": {"native_task", "run"},
        "planned": {"name", "service", "image"},
        "created": {"name", "container_id"},
        "container-stopped": {"name", "container_id"},
        "client-planned": {"name", "command_sha256", "container_id", "maintenance"},
        "client-bound": {"name", "process"},
        "client-stopped": {"name", "process"},
        "client-unstarted": {"name"},
        "network-planned": {"name"},
        "network-created": {"name", "network_id"},
        "network-stopped": {"name", "network_id"},
        "model-admitted": {"count"},
        "check-admitted": {"count"},
        "stop-observed": {"observed_ns"},
        "completion-started": {"native_task", "run", "evidence_sha256"},
        "verified": {"native_task", "run", "evidence_sha256"},
        "awaiting-review": {"native_task", "run", "evidence_sha256"},
        "stopped": {"native_task", "run", "observer"},
    }
    if value["kind"] == "reviewer-stage":
        extensions["completion-started"] |= {"receipt_sha256"}
    phase = value.get("phase")
    if (
        phase not in extensions
        or set(value) != common | {"admission"} | extensions[phase]
    ):
        raise ValueError("Invalid coder lifecycle record.")
    stage = next(
        (
            r
            for r in records
            if r["kind"] == value["kind"]
            and r["phase"] == "admitted"
            and r["generation"] == value["admission"]
        ),
        None,
    )
    if stage is None or any(
        value[k] != stage[k] for k in ("project", "task", "enrollment")
    ):
        raise ValueError("Coder lifecycle admission binding changed.")
    prior = [r for r in records if r.get("admission") == stage["generation"]]
    if len(prior) + 1 >= MAX_EVENTS or any(
        r["phase"] in {"verified", "stopped", "awaiting-review"} for r in prior
    ):
        raise ValueError("Coder lifecycle terminal or capacity exhausted.")
    if "name" in value and (
        not isinstance(value["name"], str)
        or not re.fullmatch("emuru-coder-[a-z0-9-]{8,100}", value["name"])
    ):
        raise ValueError("Invalid coder resource name.")
    if phase == "planned" and (
        value["service"] not in {"gateway", "inference", "check"}
        or not re.fullmatch("sha256:[0-9a-f]{64}", value["image"])
        or len(prior) + 16 >= MAX_EVENTS - STOP_EVENTS
    ):
        raise ValueError("Coder resource or remaining stop capacity invalid.")
    if (
        "container_id" in value
        and not (phase == "client-planned" and value["container_id"] is None)
        and (
            not isinstance(value["container_id"], str)
            or not re.fullmatch("[0-9a-f]{64}", value["container_id"])
        )
    ):
        raise ValueError("Invalid exact coder container identity.")
    if phase == "client-planned" and (
        not isinstance(value["command_sha256"], str)
        or not re.fullmatch("[0-9a-f]{64}", value["command_sha256"])
    ):
        raise ValueError("Invalid coder child command binding.")
    if phase == "client-planned":
        if type(value["maintenance"]) is not bool:
            raise ValueError("Coder maintenance intent invalid.")
        ceiling = MAX_EVENTS - 4 if value["maintenance"] else MAX_EVENTS - STOP_EVENTS
        if len(prior) + 3 >= ceiling:
            raise ValueError(
                "Coder lifecycle capacity exhausted; stop/cleanup reserve retained."
            )
    if "network_id" in value and (
        not isinstance(value["network_id"], str)
        or not re.fullmatch("[0-9a-f]{64}", value["network_id"])
    ):
        raise ValueError("Invalid exact coder network identity.")
    predecessor = {
        "created": "planned",
        "container-stopped": "created",
        "client-bound": "client-planned",
        "client-stopped": "client-bound",
        "network-created": "network-planned",
        "network-stopped": "network-created",
        "client-unstarted": "client-planned",
    }.get(phase)
    if predecessor and not any(
        r["phase"] == predecessor
        and r["name"] == value["name"]
        and all(
            r.get(k) == value[k]
            for k in ("container_id", "network_id", "process")
            if k in value and k in r
        )
        for r in prior
    ):
        raise ValueError("Coder resource lacks exact prior identity.")
    if phase in {"client-bound", "client-stopped"} and not _valid_process(
        value["process"]
    ):
        raise ValueError("Invalid coder client identity.")
    if phase in {"claimed", "verified", "awaiting-review", "completion-started"} and (
        value["native_task"] != stage["task"]
        or type(value["run"]) is not int
        or value["run"] <= 0
    ):
        raise ValueError("Invalid coder native run.")
    if phase == "claimed" and not any(r["phase"] == "claim-started" for r in prior):
        raise ValueError("Coder claim lacks durable intent.")
    if phase in {"model-admitted", "check-admitted"}:
        if len(prior) + 1 >= MAX_EVENTS - STOP_EVENTS:
            raise ValueError(
                "Coder lifecycle capacity exhausted; stop/cleanup reserve retained."
            )
        counter = (
            (
                "reviewer_iterations"
                if stage["kind"] == "reviewer-stage"
                else "coder_iterations"
            )
            if phase == "model-admitted"
            else "checks"
        )
        count = sum(r["phase"] == phase for r in prior)
        if (
            type(value["count"]) is not int
            or value["count"] != count + 1
            or value["count"] > stage["reserved"][counter]
        ):
            raise ValueError("Coder mandatory call/check counter invalid or exhausted.")
    if phase == "stop-observed" and (
        type(value["observed_ns"]) is not int
        or value["observed_ns"] < stage["started_ns"]
    ):
        raise ValueError("Invalid coder cancellation observation.")
    if phase in {"verified", "awaiting-review"}:
        if not re.fullmatch(
            "[0-9a-f]{64}", value["evidence_sha256"]
        ) or not resources_stopped(prior):
            raise ValueError("Coder completion lacks exact resource stop proof.")
        if not any(r["phase"] == "claimed" and r["run"] == value["run"] for r in prior):
            raise ValueError("Coder completion native run changed.")
    if (
        phase == "completion-started"
        and value["kind"] == "reviewer-stage"
        and not re.fullmatch("[0-9a-f]{64}", str(value["receipt_sha256"]))
    ):
        raise ValueError("Reviewer acceptance receipt digest invalid.")
    if phase == "stopped" and (
        not _valid_process(value["observer"])
        or value["observer"] == stage["launcher"]
        or not coder_board.launcher_stopped(stage["launcher"])
        or not resources_stopped(prior)
        or value["native_task"] != stage["task"]
        or (
            value["run"] is not None
            and (
                type(value["run"]) is not int
                or value["run"] <= 0
                or not any(
                    r["phase"] == "claimed" and r["run"] == value["run"] for r in prior
                )
            )
        )
    ):
        raise ValueError(
            "Independent coder launcher/client/container stop proof required."
        )
    if phase not in {"model-admitted", "check-admitted"} and any(
        r["phase"] == phase and r.get("name") == value.get("name") for r in prior
    ):
        raise ValueError("Coder lifecycle operation already attempted.")


def resources_stopped(events):
    return (
        all(
            any(
                r["phase"] == "container-stopped" and r["name"] == p["name"]
                for r in events
            )
            for p in events
            if p["phase"] == "planned"
        )
        and all(
            any(
                r["phase"] == "network-stopped" and r["name"] == p["name"]
                for r in events
            )
            for p in events
            if p["phase"] == "network-planned"
        )
        and all(
            any(
                r["phase"] in {"client-stopped", "client-unstarted"}
                and r["name"] == p["name"]
                and (
                    r["phase"] == "client-unstarted"
                    or coder_board.launcher_stopped(r["process"])
                )
                for r in events
            )
            for p in events
            if p["phase"] == "client-planned"
        )
    )


def load(home, grant):
    with supervisor._locked(home) as (parent, size, marker):
        records, _ = supervisor._records(parent, size, marker)
        stage = next(
            (
                r
                for r in records
                if r["kind"] == "coder-stage"
                and r["phase"] == "admitted"
                and r["grant_sha256"] == digest(grant)
            ),
            None,
        )
        if (
            stage is None
            or stage["grant_sha256"] != digest(grant)
            or stage["reserved"] != allowance(grant)
        ):
            raise ValueError("Exact coder admission/grant/reservation required.")
        folder = coder_board.attempt_path(home, grant)
        if grant["schema"] in {2, 3, 4} and folder.exists():
            from emuru.projects.coder.history.coder_review import check_loop

            check_loop(folder, grant)
            if coder_board._read_json(folder / "coder-stage.json") != {
                "schema": 1,
                "boot_id": stage["launcher"]["boot_id"],
                "started_ns": stage["started_ns"],
                "deadline_ns": stage["deadline_ns"],
            }:
                raise ValueError(
                    "Coder M5 reservation deadline conflicts with supervisor."
                )
        return {**stage, "admission": digest(stage)}


class CoderStage:
    """Host-only capability for this admitted stage, never a worker credential."""

    def __init__(self, home, root, grant):
        self.home, self.root, self.grant = home, root, grant
        self.stage = load(home, grant)

    def records(self):
        with supervisor._locked(self.home) as (parent, size, marker):
            records, _ = supervisor._records(parent, size, marker)
        if not any(
            r == {k: v for k, v in self.stage.items() if k != "admission"}
            for r in records
        ):
            raise ValueError("Coder admission missing or changed.")
        return records


def projection(home, root, records, enrollment):
    stage = next(
        (
            r
            for r in reversed(records)
            if r["kind"] in {"coder-stage", "reviewer-stage"}
            and r["phase"] == "admitted"
            and r["enrollment"] == enrollment["generation"]
        ),
        None,
    )
    if stage is None:
        return {}
    result = {
        "adapter": "reviewer" if stage["kind"] == "reviewer-stage" else "coder",
        "stage": "reviewer" if stage["kind"] == "reviewer-stage" else "coder",
        "execution": "uncertain",
        "stage_deadline_ns": stage["deadline_ns"],
        "stop_requested": control_state(records, enrollment) == "revoked",
    }
    events = [r for r in records if r.get("admission") == stage["generation"]]
    result["actual"] = {
        "model_calls": sum(r["phase"] == "model-admitted" for r in events),
        "checks": sum(r["phase"] == "check-admitted" for r in events),
    }
    claimed = next((r for r in events if r["phase"] == "claimed"), None)
    if claimed or any(r["phase"] == "stopped" for r in events):
        from emuru.projects import board

        folder = coder_board._find_attempt(home, stage["task"])
        if folder is None:
            raise ValueError("Supervised coder attempt missing.")
        grant = coder_board.load_grant(folder / "grant.json")
        with board.project_board_readonly(home, root) as (kb, db):
            card = kb.get_task(db, stage["task"])
            observed = native_status(home, root, grant, card, kb, db)
        if observed["status"] == "tested local result / awaiting owner review":
            result.update(execution="finished", verified_outcome=observed["status"])
        elif observed["status"] == "awaiting_review":
            result.update(
                execution="awaiting_review",
                verified_outcome="checked coder evidence; awaiting first independent review",
            )
        elif observed["status"] in {
            "verified",
            "changes_requested",
            "review_rejected",
            "blocked",
            "stopped",
        }:
            result.update(execution="finished", verified_outcome=observed["status"])
    if any(r["phase"] in {"planned", "stopped"} for r in events) and resources_stopped(
        events
    ):
        result["stop_proof"] = "recorded exact client/container stop"
    return result


def evidence(stage, folder, run):
    from emuru.vault.mutations import _read_private, verify_evidence

    data = _read_private(
        Path(folder) / "evidence.json", stage.grant["limits"]["artifact_bytes"]
    )
    sha = hashlib.sha256(data).hexdigest()
    report = verify_evidence(folder, sha, task_run=run)
    if report["image"] != stage.stage["image"]:
        raise ValueError("Coder evidence image differs from admission.")
    records = stage.records()
    events = [r for r in records if r.get("admission") == stage.stage["generation"]]
    checks = sum(r["phase"] == "check-admitted" for r in events)
    calls = sum(r["phase"] == "model-admitted" for r in events)
    if (
        len(report["checks"]) > checks
        or (report["success"] and len(report["checks"]) != checks)
        or (
            "model_calls" in report["native"]
            and report["native"]["model_calls"] != calls
        )
    ):
        raise ValueError(
            "Coder mandatory call/check accounting conflicts with evidence."
        )
    return report, sha, events


def stopped_status(events, card, kb, db, profile):
    stopped = next((r for r in events if r["phase"] == "stopped"), None)
    if stopped is None:
        return None
    claim = next((r for r in events if r["phase"] == "claimed"), None)
    run_id = stopped["run"]
    latest = kb.latest_run(db, card.id)
    if (
        not resources_stopped(events)
        or stopped["native_task"] != card.id
        or card.current_run_id is not None
        or getattr(card, "worker_pid", None) is not None
        or (
            run_id is None
            and (
                claim is not None
                or card.status not in {"blocked", "ready", "review"}
                or latest is not None
                and latest.ended_at is None
            )
        )
        or (
            run_id is not None
            and (
                claim is None
                or claim["run"] != run_id
                or card.status != "blocked"
                or latest is None
                or latest.id != run_id
                or latest.task_id != card.id
                or latest.profile != profile
                or latest.ended_at is None
                or latest.outcome != "blocked"
            )
        )
    ):
        raise ValueError("Historical stage stop lacks exact card/run proof.")
    return {"status": "stopped", "run": run_id}


def native_status(home, root, grant, card, kb, db):
    """Observational only; a native done flag alone proves no completion."""
    folder = coder_board.attempt_path(home, grant)
    with supervisor._locked(home) as (parent, size, marker):
        records, _ = supervisor._records(parent, size, marker)
    if not any(
        r["kind"] == "coder-stage" and r["phase"] == "admitted" and r["task"] == card.id
        for r in records
    ):
        return coder_board._status(kb, db, card, home, root, folder, grant)

    stage = current_stage(home, root, grant)
    if stage.stage["kind"] == "reviewer-stage":
        return review_status(stage, folder, card, kb, db)
    events = [r for r in records if r.get("admission") == stage.stage["generation"]]
    stopped = stopped_status(events, card, kb, db, coder_board.CODER)
    if stopped is not None:
        return stopped
    claim = next((r for r in events if r["phase"] == "claimed"), None)
    if claim is None:
        return {
            "status": "uncertain",
            "detail": "Coder reservation charged; native claim outcome unproven; no replay.",
        }
    run = {"task": card.id, "run": claim["run"]}
    latest = kb.latest_run(db, card.id)
    actual = kb.get_run(db, run["run"])
    if (
        latest is None
        or actual is None
        or latest.id != run["run"]
        or actual.task_id != card.id
        or actual.profile != coder_board.CODER
    ):
        raise ValueError("Coder native run superseded or incompatible.")
    final = next(
        (r for r in events if r["phase"] in {"verified", "awaiting-review", "stopped"}),
        None,
    )
    if grant["schema"] == 1 and card.status in {"done", "archived"}:
        report, sha, _ = evidence(stage, folder, run)
        if (
            not report["success"]
            or not resources_stopped(events)
            or (final and final.get("evidence_sha256") != sha)
        ):
            raise ValueError("Coder final evidence changed.")
        return coder_board._status(kb, db, card, home, root, folder, grant)
    if final and final["phase"] == "awaiting-review":
        report, sha, _ = evidence(stage, folder, run)
        if (
            not report["success"]
            or sha != final["evidence_sha256"]
            or card.current_run_id != run["run"]
            or card.status != "running"
        ):
            raise ValueError("Coder awaiting-review evidence/native binding changed.")
        return {
            "status": "awaiting_review",
            "task": card.id,
            "run": run["run"],
            "detail": "Checked coder evidence; independent review not admitted.",
        }
    return {
        "status": "uncertain",
        "task": card.id,
        "run": run["run"],
        "detail": "Coder effects uncertain; inspect exact processes; no replay.",
    }


def review_allowance():
    # Review artifacts consume the existing coder/M5 artifact reservation once.
    return {
        **dict.fromkeys(supervisor.COUNTERS, 0),
        "reviewer_runs": 1,
        "active_seconds": reviewer.SECONDS,
        "reviewer_iterations": reviewer.ITERATIONS,
        "output_bytes": reviewer.OUTPUT_BYTES,
    }


class ReviewStage(CoderStage):
    """Reuse the exact-process transport; reviewer capability admits models only."""

    def __init__(self, home, root, grant):
        self.home, self.root, self.grant = home, root, grant
        with supervisor._locked(home) as (parent, size, marker):
            records, _ = supervisor._records(parent, size, marker)
        stage = next(
            (
                r
                for r in records
                if r["kind"] == "reviewer-stage"
                and r["phase"] == "admitted"
                and r["grant_sha256"] == digest(grant)
            ),
            None,
        )
        if stage is None or stage["reserved"] != review_allowance():
            raise ValueError("Exact reviewer admission/grant/reservation required.")
        self.stage = {**stage, "admission": digest(stage)}


def current_stage(home, root, grant):
    with supervisor._locked(home) as (parent, size, marker):
        records, _ = supervisor._records(parent, size, marker)
    if any(
        r["kind"] == "reviewer-stage"
        and r["phase"] == "admitted"
        and r["grant_sha256"] == digest(grant)
        for r in records
    ):
        return ReviewStage(home, root, grant)
    return CoderStage(home, root, grant)


def review_status(stage, folder, card, kb, db):
    records = stage.records()
    events = [r for r in records if r.get("admission") == stage.stage["generation"]]
    stopped = stopped_status(events, card, kb, db, reviewer.REVIEWER)
    if stopped is not None:
        return stopped
    result = reviewer.status(kb, db, card, stage.home, stage.root, stage.grant, folder)
    if result and result["status"] in {
        "verified",
        "changes_requested",
        "review_rejected",
        "blocked",
    }:
        receipt = result["evidence"]
        if (
            not resources_stopped(events)
            or receipt["model_calls"]
            != sum(r["phase"] == "model-admitted" for r in events)
            or reviewer._stage(folder / "review")["deadline_ns"]
            != stage.stage["deadline_ns"]
        ):
            raise ValueError("Supervised reviewer completion proof incomplete.")
        return result
    return {
        "status": "uncertain",
        "detail": "Review attempted; inspect stop/evidence; no replacement or replay.",
    }
