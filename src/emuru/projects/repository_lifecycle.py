"""Durable repository attempt ownership and historical effect receipts."""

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
    "native-verified": {"output"},
    "removed": set(),
    "finished": {"outcome", "evidence"},
}


def history(records, attempt):
    return [r for r in records if r["kind"] == KIND and r["attempt"] == attempt]


def pending(records):
    latest = {r["attempt"]: r for r in records if r["kind"] == KIND}
    return [attempt for attempt, fact in latest.items() if fact["phase"] != "finished"]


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
        and phase not in {"native-verified", "finished"}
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
    elif phase == "native-verified":
        valid = (
            last == "claim"
            and events[0]["engine"] == NATIVE_ENGINE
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
            last in {"claim", "removed", "native-verified"}
            and value["outcome"] in {"completed", "failed", "interrupted"}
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
                emergency=phase in {"removed", "finished"},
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
    def effect(self, attempt, fingerprint, phase=None, **fields):
        with transaction(self.home, write=phase is not None) as (records, append):
            grant = authority.require_reservation(records, attempt, fingerprint)
            self.require_card(records, attempt)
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
            else:
                events = history(records, attempt)
                if phase is not None and (
                    not events or events[0]["engine"] != self.engine
                ):
                    raise ValueError("Repository effect has no launcher ownership.")
            if phase is not None:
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
                raise ValueError("Repository baseline differs from HEAD.")

    def require_card(self, records, attempt):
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
        if self.native_run is None:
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

    def finish(self, attempt, fingerprint, outcome, evidence):
        from emuru.projects.coder_board import _write_new
        from emuru.projects.scout import encoded
        from emuru.vault.mutations import directory, private_directory

        with transaction(self.home, write=True) as (records, append):
            events = history(records, attempt)
            if not events or events[0]["engine"] != self.engine:
                raise ValueError("Repository result has no launcher ownership.")
            if any(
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
            # The digest selects immutable bytes; orphan evidence is never a result.
            data = encoded(evidence)
            evidence_id = digest(evidence)
            folder = self.home / "emuru-projects/repository-results"
            folder.mkdir(mode=0o700, exist_ok=True)
            with directory(folder) as fd:
                private_directory(fd)
                path = folder / f"{attempt}-{evidence_id}.json"
                if not path.exists():
                    _write_new(folder, path.name, data)
            if outcome == "completed" and self.engine == NATIVE_ENGINE:
                append(attempt, fingerprint, "native-verified", output=evidence_id)
            else:
                append(
                    attempt,
                    fingerprint,
                    "finished",
                    outcome=outcome,
                    evidence=evidence_id,
                )
                return
        self._finish_native(attempt, fingerprint, evidence_id)

    def _finish_native(self, attempt, fingerprint, evidence_id):
        with transaction(self.home, write=True) as (records, append):
            grant = authority.require_reservation(records, attempt, fingerprint)
            self.require_card(records, attempt)
            self.require_baseline(records, grant)
            append(
                attempt,
                fingerprint,
                "finished",
                outcome="completed",
                evidence=evidence_id,
            )
