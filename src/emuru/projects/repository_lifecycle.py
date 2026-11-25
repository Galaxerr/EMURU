"""Durable repository attempt ownership and historical effect receipts."""

import json
import re
from contextlib import contextmanager
from pathlib import Path

from emuru.projects import repository_authority as authority
from emuru.projects import supervisor
from emuru.projects.scout import digest, git

SCHEMA = 1
NATIVE_ENGINE = "native-coder"
KIND = "repository-stage"
STAGES = ("infer", "review", "check")
HEADER = {"schema", "generation", "previous", "kind"}
PHASES = {
    "claim": {"engine"},
    "creating": {"stage", "slot"},
    "sending": set(),
    "created": {"container"},
    "starting": set(),
    "model": {"stage"},
    "observed": {"output"},
    "native-observed": {"output", "effect"},
    "native-verified": {"output"},
    "native-terminal": {"output", "outcome"},
    "removed": set(),
    "finished": {"outcome", "evidence"},
}


class ResultAuthorityEnded(ValueError):
    pass


class BaselineChanged(ValueError):
    pass


def history(records, attempt):
    return [r for r in records if r["kind"] == KIND and r["attempt"] == attempt]


def pending(records):
    latest = {r["attempt"]: r for r in records if r["kind"] == KIND}
    return [attempt for attempt, fact in latest.items() if fact["phase"] != "finished"]


def admission_pending_bytes(records):
    pending_intents = set()
    for record in records:
        if record["kind"] == "repository-intent-prepared":
            pending_intents.add(record["attempt"])
        elif record["kind"] in {"repository-intent", "repository-intent-refused"}:
            pending_intents.discard(record["attempt"])
    return len(pending_intents) * supervisor.RECEIPT_BYTES


def reservation(records, attempt):
    return next(
        (
            r
            for r in records
            if r["kind"] == "repository-reservation" and r["attempt"] == attempt
        ),
        None,
    )


def validate_record(value, records):
    attempt, phase = value.get("attempt"), value.get("phase")
    if (
        not isinstance(attempt, str)
        or not re.fullmatch("[0-9a-f]{32}", attempt)
        or not isinstance(phase, str)
        or phase not in PHASES
        or set(value) != HEADER | {"attempt", "grant", "phase"} | PHASES[phase]
    ):
        raise ValueError("Invalid repository stage receipt.")
    grant = reservation(records, attempt)
    events = history(records, attempt)
    last = events[-1]["phase"] if events else None
    if grant is None or value["grant"] != digest(grant):
        raise ValueError("Repository stage grant binding changed.")
    if (
        events
        and events[0]["engine"] == NATIVE_ENGINE
        and phase
        not in {"native-observed", "native-verified", "native-terminal", "finished"}
    ):
        raise ValueError(
            "Native repository work cannot record legacy launcher effects."
        )
    if phase == "claim":
        valid = (
            last is None
            and not pending(records)
            and isinstance(value["engine"], str)
            and bool(re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", value["engine"]))
        )
    elif phase == "creating":
        created = [r for r in events if r["phase"] == "creating"]
        valid = (
            last in {"claim", "removed"}
            and value["stage"] in STAGES
            and type(value["slot"]) is int
            and value["slot"] == len(created)
            and (
                value["stage"] == ("infer", "review")[len(created)]
                if len(created) < 2
                else value["stage"] == "check"
                and len(created) < 2 + grant["limits"]["checks"]
            )
        )
    elif phase == "sending":
        valid = last == "creating"
    elif phase == "created":
        valid = last == "sending" and authority._token(
            value["container"], "[0-9a-f]{64}"
        )
    elif phase == "starting":
        valid = last == "created"
    elif phase == "model":
        current = next((r for r in reversed(events) if r["phase"] == "creating"), None)
        valid = (
            last == "starting"
            and current["stage"] == value["stage"]
            and value["stage"] in {"infer", "review"}
        )
    elif phase == "observed":
        current = next((r for r in reversed(events) if r["phase"] == "creating"), None)
        valid = (
            current is not None
            and last == ("starting" if current["stage"] == "check" else "model")
            and authority._token(value["output"], "[0-9a-f]{64}")
        )
    elif phase == "native-observed":
        limit = {"check": "checks", "review": "model_iterations"}.get(value["effect"])
        valid = (
            last in {"claim", "native-observed"}
            and events[0]["engine"] == NATIVE_ENGINE
            and limit is not None
            and sum(e.get("effect") == value["effect"] for e in events)
            < grant["limits"][limit]
            and authority._token(value["output"], "[0-9a-f]{64}")
        )
    elif phase == "native-verified":
        valid = (
            last in {"claim", "native-observed"}
            and events[0]["engine"] == NATIVE_ENGINE
            and authority._token(value["output"], "[0-9a-f]{64}")
        )
    elif phase == "native-terminal":
        valid = (
            last in {"claim", "native-observed", "native-verified"}
            and events[0]["engine"] == NATIVE_ENGINE
            and value["outcome"] in {"failed", "interrupted"}
            and authority._token(value["output"], "[0-9a-f]{64}")
        )
    elif phase == "removed":
        valid = last in {
            "creating",
            "sending",
            "created",
            "starting",
            "model",
            "observed",
        }
    else:
        valid = (
            last in {"claim", "removed", "native-verified", "native-terminal"}
            and value["outcome"] in {"completed", "failed", "interrupted"}
            and (
                last != "native-terminal"
                or (events[-1]["outcome"], events[-1]["output"])
                == (value["outcome"], value["evidence"])
            )
            and (
                value["outcome"] != "completed"
                or last == "native-verified"
                and events[-1]["output"] == value["evidence"]
                or [r["stage"] for r in events if r["phase"] == "creating"]
                == ["infer", "review", *(["check"] * len(grant["scope"]["checks"]))]
                and sum(r["phase"] == "observed" for r in events)
                == 2 + len(grant["scope"]["checks"])
            )
            and authority._token(value["evidence"], "[0-9a-f]{64}")
        )
    if not valid:
        raise ValueError("Invalid or duplicate repository stage transition.")


@contextmanager
def transaction(home, *, write=False):
    with supervisor._locked(home, write=write) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)

        def append(attempt, fingerprint, phase, **fields):
            return supervisor._append(
                Path(home) / "emuru-projects/supervisor",
                records,
                size,
                {
                    "kind": KIND,
                    "attempt": attempt,
                    "grant": fingerprint,
                    "phase": phase,
                    **fields,
                },
                emergency=phase in {"removed", "native-terminal", "finished"},
            )[0]

        yield records, append


def require_native_evidence(grant, contracts, evidence):
    from emuru.projects.repository_checks import check_evidence

    candidate = evidence.get("candidate")
    review = evidence.get("review", {})
    checks = evidence.get("checks", {})
    if (
        evidence.get("head") != grant["head"]
        or not authority._token(candidate, "[0-9a-f]{64}")
        or not evidence.get("patch")
        or not evidence.get("changed")
        or not set(evidence["changed"])
        <= set(grant["scope"]["write"] + grant["scope"]["create"])
        or review.get("accepted") is not True
        or review.get("candidate") != candidate
        or set(checks) != set(grant["scope"]["checks"])
        or any(
            check.get("candidate") != candidate
            or type(check.get("exit")) is not int
            or check["exit"] != 0
            or not check_evidence(contracts[name], check.get("cases"))
            for name, check in checks.items()
        )
    ):
        raise ValueError("Repository completion lacks bound independent evidence.")


class Journal:
    def __init__(self, home, engine):
        self.home, self.engine = Path(home), engine
        self.native_run = None

    def binding(self, attempt):
        with transaction(self.home) as (records, _):
            grant = reservation(records, attempt)
            if grant is None:
                raise ValueError("Repository attempt is not bound.")
            return digest(grant)

    def checks(self, attempt, fingerprint):
        with transaction(self.home) as (records, _):
            grant = authority.require_reservation(records, attempt, fingerprint)
            self.require_card(records, attempt)
            policy = authority._active(records, grant["repository"])
            catalogue = authority.bound_checks(self.home, policy)
            checks = {name: catalogue[name] for name in grant["scope"]["checks"]}
            if not all(
                item["path"] in grant["scope"]["read"] for item in checks.values()
            ):
                raise ValueError("Repository check is outside the approved snapshot.")
            return checks

    def pending(self):
        with transaction(self.home) as (records, _):
            result = []
            for attempt in pending(records):
                events = history(records, attempt)
                if events[0]["engine"] != self.engine:
                    raise ValueError(
                        "Unresolved repository attempt belongs to another engine."
                    )
                result.append(events)
            return result

    def queued(self):
        with transaction(self.home) as (records, _):
            for grant in records:
                if (
                    grant["kind"] != "repository-reservation"
                    or "intent" not in grant
                    or history(records, grant["attempt"])
                    or any(
                        r["kind"] == "repository-intent-refused"
                        and r["attempt"] == grant["attempt"]
                        for r in records
                    )
                ):
                    continue
                try:
                    authority.require_reservation(
                        records, grant["attempt"], digest(grant)
                    )
                except ValueError:
                    continue
                return grant["attempt"]
        return None

    @contextmanager
    def effect(self, attempt, fingerprint, phase=None, *, resume=None, **fields):
        with transaction(self.home, write=phase is not None) as (records, append):
            grant = authority.require_reservation(records, attempt, fingerprint)
            self.require_card(records, attempt, ready=resume == "ready")
            if self.engine == NATIVE_ENGINE or phase in {"sending", "starting"}:
                self.require_baseline(records, grant)
            if phase == "claim":
                from emuru.projects.supervisor_scout import unresolved

                if unresolved(records):
                    raise ValueError("Legacy project work remains active or uncertain.")
                if fields.get("engine") != self.engine:
                    raise ValueError(
                        "Repository claim engine differs from enrolled engine."
                    )
                if resume:
                    events = history(records, attempt)
                    if len(events) != 1 or events[0]["engine"] != self.engine:
                        raise ValueError("Repository claim cannot be resumed.")
            else:
                events = history(records, attempt)
                if phase is not None and (
                    not events or events[0]["engine"] != self.engine
                ):
                    raise ValueError("Repository effect has no launcher ownership.")
            if phase is not None and resume is None:
                append(attempt, fingerprint, phase, **fields)
            yield grant

    def receipt(self, attempt, fingerprint, phase, **fields):
        with transaction(self.home, write=True) as (records, append):
            events = history(records, attempt)
            if not events or events[0]["engine"] != self.engine:
                raise ValueError("Repository stage has no launcher ownership.")
            append(attempt, fingerprint, phase, **fields)

    def require_baseline(self, records, grant):
        from emuru.vault.mutations import directory

        active = authority._active(records, grant["repository"])
        root = authority.repository_source(
            self.home, grant["repository"], active["binding"]
        )
        with directory(root), directory(root / ".git"):
            if (
                git(root, "rev-parse", "--verify", "HEAD").decode().strip()
                != grant["head"]
            ):
                raise BaselineChanged("Repository baseline differs from HEAD.")

    def require_card(self, records, attempt, *, ready=False):
        from emuru.projects.board import require_repository_card

        try:
            intent = next(
                r
                for r in records
                if r["kind"] == "repository-intent" and r["attempt"] == attempt
            )
        except StopIteration:
            raise ValueError(
                "Repository attempt lacks an acknowledged native card."
            ) from None
        if ready:
            require_repository_card(self.home, intent, ready=True)
        elif self.native_run is None:
            require_repository_card(self.home, intent)
        else:
            require_repository_card(self.home, intent, run=self.native_run)

    def export(self, attempt, fingerprint):
        import tempfile

        from emuru.projects.scout import inspect_snapshot

        with transaction(self.home) as (records, _):
            authority.require_reservation(records, attempt, fingerprint)
            self.require_card(records, attempt)
        with tempfile.TemporaryDirectory() as stage:
            snapshot = authority.export_reservation(
                self.home, stage, attempt, fingerprint
            )
            info = inspect_snapshot(snapshot)
            return {
                row["path"]: (snapshot / str(i)).read_bytes().decode()
                for i, row in enumerate(info["files"])
            }

    def store_evidence(self, attempt, evidence):
        import os

        from emuru.models.gateway import write_private
        from emuru.projects.scout import encoded
        from emuru.vault.mutations import directory, private_directory

        evidence_id = digest(evidence)
        folder = self.home / "emuru-projects/repository-results"
        folder.mkdir(mode=0o700, exist_ok=True)
        with directory(folder) as fd:
            private_directory(fd)
            path = folder / f"{attempt}-{evidence_id}.json"
            if not path.exists():
                write_private(path, encoded(evidence).decode())
                os.fsync(fd)
        return evidence_id

    def read_evidence(self, attempt, evidence_id):
        from emuru.projects.coder_runtime import _read_private
        from emuru.projects.reviewer import unique_fields

        data = _read_private(
            self.home
            / "emuru-projects/repository-results"
            / f"{attempt}-{evidence_id}.json",
            8 * 1024 * 1024,
        )
        evidence = json.loads(data, object_pairs_hook=unique_fields)
        if not isinstance(evidence, dict) or digest(evidence) != evidence_id:
            raise ValueError("Repository recovery evidence digest differs.")
        return evidence

    def observe(self, attempt, fingerprint, effect, report):
        with transaction(self.home, write=True) as (records, append):
            events = history(records, attempt)
            if not events or events[0]["engine"] != NATIVE_ENGINE:
                raise ValueError("Repository observation has no native ownership.")
            self.require_card(records, attempt)
            append(
                attempt,
                fingerprint,
                "native-observed",
                effect=effect,
                output=self.store_evidence(attempt, report),
            )

    def progress(self, attempt):
        with transaction(self.home) as (records, _):
            fact = next(
                (
                    e
                    for e in reversed(history(records, attempt))
                    if e["phase"] == "native-observed"
                ),
                None,
            )
        return self.read_evidence(attempt, fact["output"]) if fact else {}

    def finish(self, attempt, fingerprint, outcome, evidence):
        with transaction(self.home, write=True) as (records, append):
            events = history(records, attempt)
            if not events or events[0]["engine"] != self.engine:
                raise ValueError("Repository result has no launcher ownership.")
            if (outcome == "completed" or self.engine != NATIVE_ENGINE) and any(
                r["kind"] == "repository-intent" and r["attempt"] == attempt
                for r in records
            ):
                self.require_card(records, attempt)
            if outcome == "completed":
                grant = authority.require_reservation(records, attempt, fingerprint)
                self.require_baseline(records, grant)
                contracts = authority.bound_checks(
                    self.home, authority._active(records, grant["repository"])
                )
                if self.engine == NATIVE_ENGINE:
                    require_native_evidence(grant, contracts, evidence)
            evidence_id = self.store_evidence(attempt, evidence)
            if outcome == "completed" and self.engine == NATIVE_ENGINE:
                append(attempt, fingerprint, "native-verified", output=evidence_id)
            elif self.engine == NATIVE_ENGINE:
                append(
                    attempt,
                    fingerprint,
                    "native-terminal",
                    output=evidence_id,
                    outcome=outcome,
                )
            else:
                append(
                    attempt,
                    fingerprint,
                    "finished",
                    outcome=outcome,
                    evidence=evidence_id,
                )
                return

    def reconcile(self, root, intent, fingerprint):
        from emuru.projects import board

        attempt = intent["attempt"]
        with transaction(self.home, write=True) as (records, append):
            events = history(records, attempt)
            last = events[-1]
            committed = last["phase"] == "finished"
            outcome = last.get("outcome", "completed")
            evidence_id = last["evidence"] if committed else last["output"]
            evidence = self.read_evidence(attempt, evidence_id)
            state, run = board.repository_run(
                self.home,
                root,
                intent,
                evidence=evidence_id
                if outcome == "completed" and not committed
                else None,
            )
            if outcome == "completed" and state != "done" and not committed:
                try:
                    grant = authority.require_reservation(records, attempt, fingerprint)
                    self.require_baseline(records, grant)
                except ValueError as error:
                    raise ResultAuthorityEnded(
                        "Repository result authority ended."
                    ) from error
                require_native_evidence(
                    grant,
                    authority.bound_checks(
                        self.home, authority._active(records, grant["repository"])
                    ),
                    evidence,
                )
            if state in {"running", "ready"}:
                if outcome == "completed" and run is None:
                    raise ValueError("Verified repository result lacks a native run.")
                if not board.finish_repository_card(
                    self.home, root, intent["task"], run, outcome, evidence=evidence_id
                ):
                    raise ValueError("Repository board teardown is uncertain.")
            elif outcome == "completed" and state != "done":
                raise ValueError(
                    "Verified repository result lacks a completed native run."
                )
            elif outcome != "completed" and state == "done":
                raise ValueError(
                    "Native repository completion conflicts with the terminal receipt."
                )
            if not committed:
                append(
                    attempt,
                    fingerprint,
                    "finished",
                    outcome=outcome,
                    evidence=evidence_id,
                )
