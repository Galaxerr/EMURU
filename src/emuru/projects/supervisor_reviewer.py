"""Same-card independent review and the single fresh-grant supervised rework."""

from emuru.projects import reviewer, supervisor, supervisor_coder
from emuru.projects.scout import digest


def allowance():
    # Review artifacts consume the existing coder/M5 artifact reservation once.
    return {
        **dict.fromkeys(supervisor.COUNTERS, 0),
        "reviewer_runs": 1,
        "active_seconds": reviewer.SECONDS,
        "reviewer_iterations": reviewer.ITERATIONS,
        "output_bytes": reviewer.OUTPUT_BYTES,
    }


class ReviewStage(supervisor_coder.CoderStage):
    """Reuse the exact-process transport; reviewer capability admits models only."""

    def __init__(self, home, vault, root, grant):
        self.home, self.vault, self.root, self.grant = home, vault, root, grant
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
        if stage is None or stage["reserved"] != allowance():
            raise ValueError("Exact reviewer admission/grant/reservation required.")
        self.stage = {**stage, "admission": digest(stage)}


def current_stage(home, vault, root, grant):
    with supervisor._locked(home) as (parent, size, marker):
        records, _ = supervisor._records(parent, size, marker)
    if any(
        r["kind"] == "reviewer-stage"
        and r["phase"] == "admitted"
        and r["grant_sha256"] == digest(grant)
        for r in records
    ):
        return ReviewStage(home, vault, root, grant)
    return supervisor_coder.CoderStage(home, vault, root, grant)


def native_status(stage, folder, card, kb, db):
    records = stage.records()
    events = [r for r in records if r.get("admission") == stage.stage["generation"]]
    stopped = supervisor_coder.stopped_status(events, card, kb, db, reviewer.REVIEWER)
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
            not supervisor_coder.resources_stopped(events)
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
