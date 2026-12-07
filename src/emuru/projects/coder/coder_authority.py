"""Standing repository policy and spent reservations in the supervisor journal."""

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

from emuru.models.gateway import private_path
from emuru.projects import supervisor
from emuru.projects.coder.coder_scope import LIMITS as CODER_LIMITS
from emuru.projects.scout import MAX_FILES, digest, git, selected_path, snapshot
from emuru.projects.supervisor_lifecycle import require_admission
from emuru.vault.mutations import directory, private_directory

SCHEMA = 1
MAX_GOAL_BYTES = 1024
KINDS = {
    "repository-policy",
    "repository-revoke",
    "repository-reservation",
    "repository-cancel",
    "repository-stop",
}
SCOPE = {"read", "write", "create", "checks", "providers", "operations"}
LIMITS = {"runs", "seconds", "model_iterations", "checks", "output_bytes"}
PER_TASK_MAX = {
    "runs": CODER_LIMITS["concurrent_tasks"],
    "seconds": CODER_LIMITS["attempt_seconds"],
    "model_iterations": CODER_LIMITS["model_iterations"],
    "checks": CODER_LIMITS["check_executions"],
    "output_bytes": CODER_LIMITS["total_output_bytes"],
}
HEADER = {"schema", "kind", "generation", "previous", "repository"}
CONTROL = {"owner", "bot", "request", "text_hash", "response"}


def _token(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _positive(value):
    return type(value) is int and value > 0


def _limits(value):
    return (
        type(value) is dict
        and set(value) == LIMITS
        and all(_positive(amount) for amount in value.values())
    )


def _path(value):
    try:
        selected_path(value)
    except ValueError:
        return False
    return True


def _scope(value):
    if not (
        type(value) is dict
        and set(value) == SCOPE
        and all(
            type(items) is list
            and len(items) <= MAX_FILES
            and all(
                _path(item)
                if key in {"read", "write", "create"}
                else _token(item, r"[a-z][a-z0-9_-]{0,63}")
                for item in items
            )
            and items == sorted(set(items))
            for key, items in value.items()
        )
        and set(value["operations"]) <= {"edit", "check"}
    ):
        return False
    reads, writes, creates = (set(value[key]) for key in ("read", "write", "create"))
    return bool(
        reads - creates
        and writes | creates <= reads
        and not writes & creates
        and not any(a.startswith(b + "/") for a in reads for b in reads)
        and (not (writes or creates) or "edit" in value["operations"])
        and (not value["checks"] or "check" in value["operations"])
    )


def revocation_reserve(records):
    from emuru.projects.coder.coder_journal import pending

    active = {
        r["generation"]
        for r in records
        if r["kind"] == "repository-policy" and _active(records, r["repository"]) is r
    }
    closed = {
        r["attempt"]
        for r in records
        if r["kind"] in {"repository-cancel", "repository-intent-refused"}
        or (r["kind"] == "repository-stage" and r["phase"] == "finished")
    }
    cancellable = {
        r["attempt"]
        for r in records
        if r["kind"]
        in {"repository-intent", "repository-intent-prepared", "repository-reservation"}
        and r["policy"] in active
        and time.time() < r.get("expires", float("inf"))
    } - closed
    return 512 * (len(active) + len(cancellable)) + 2048 * len(pending(records))


def _active(records, repository):
    for record in reversed(records):
        if record.get("repository") == repository and record["kind"] in {
            "repository-policy",
            "repository-revoke",
        }:
            return record if record["kind"] == "repository-policy" else None
    return None


def _catalogue_path(home, repository, binding):
    from emuru.projects.scout import unique_fields
    from emuru.vault.mutations import _read_private

    try:
        catalogue = json.loads(
            _read_private(
                Path(home) / "emuru-projects/repository-catalogue.json", 32768
            ),
            object_pairs_hook=unique_fields,
        )
    except FileNotFoundError as error:
        raise ValueError("Trusted repository catalogue unavailable.") from error
    path = catalogue.get(repository) if type(catalogue) is dict else None
    if (
        not isinstance(path, str)
        or path == "/"
        or digest([repository, path]) != binding
    ):
        raise ValueError("Unknown or changed repository catalogue binding.")
    root = Path(path)
    if not root.is_absolute() or str(root) != path or ".." in root.parts:
        raise ValueError("Repository catalogue export root must be canonical.")
    return root


def repository_source(home, repository, binding):
    from emuru.projects.repository_destination import source_path

    return source_path(home, _catalogue_path(home, repository, binding), repository)


def attempt_ref(home, repo, records, grant):
    from emuru.projects.repository_destination import baseline_ref

    branch = next(
        (
            row.get("branch")
            for row in records
            if row["kind"] == "repository-intent" and row["attempt"] == grant["attempt"]
        ),
        None,
    )
    return baseline_ref(home, repo, grant["repository"], branch)


def checks_catalogue(home, names):
    from emuru.projects.coder.coder_checks import valid_contract
    from emuru.projects.scout import unique_fields
    from emuru.vault.mutations import _read_private

    catalogue = json.loads(
        _read_private(Path(home) / "emuru-projects/repository-checks.json", 32768),
        object_pairs_hook=unique_fields,
    )
    if type(catalogue) is not dict or set(names) - catalogue.keys():
        raise ValueError("Repository check is missing from the trusted catalogue.")
    contracts = {name: catalogue[name] for name in names}
    if not all(valid_contract(item) for item in contracts.values()):
        raise ValueError("Repository check contract is invalid.")
    return contracts


def bound_checks(home, policy):
    contracts = checks_catalogue(home, policy["scope"]["checks"])
    if policy.get("checks_binding") != digest(contracts):
        raise ValueError("Trusted repository check binding changed.")
    return contracts


def validate_record(value, records):
    kind = value["kind"]
    repository = value.get("repository")
    if not _token(repository, r"[a-z][a-z0-9_-]{0,63}"):
        raise ValueError("Invalid repository identity.")
    active = _active(records, repository)
    fields = set(value) - HEADER
    if kind in {"repository-policy", "repository-revoke", "repository-cancel"}:
        if (
            not _positive(value.get("owner"))
            or not _positive(value.get("bot"))
            or not _token(value.get("request"), "[0-9a-f]{32}")
            or not _token(value.get("text_hash"), "[0-9a-f]{64}")
            or value.get("response") != _response(kind, value["generation"])
            or any(r.get("request") == value["request"] for r in records)
        ):
            raise ValueError("Invalid or repeated repository control receipt.")
        if kind == "repository-policy":
            renewal = "setup" in value
            if renewal:
                from emuru.projects.repository_publication import working_branch

                working_branch(value.get("branch"))
            if renewal and (
                active is None
                or not _positive(value.get("issued"))
                or active["expires"] > value["issued"]
                or active.get("setup", active["request"]) != value["setup"]
                or active.get("branch", value["branch"]) != value["branch"]
                or any(
                    value.get(key) != active.get(key)
                    for key in (
                        "owner",
                        "bot",
                        "binding",
                        "scope",
                        "per_task",
                        "total",
                        "checks_binding",
                    )
                )
            ):
                raise ValueError("The expired managed repository grant changed.")
            if (
                fields
                != CONTROL
                | {"binding", "scope", "per_task", "total", "expires", "issued"}
                | ({"checks_binding"} if "checks_binding" in value else set())
                | ({"setup", "branch"} if renewal else set())
                or (
                    "checks_binding" in value
                    and not _token(value["checks_binding"], "[0-9a-f]{64}")
                )
                or (active is not None and not renewal)
                or not _token(value["binding"], "[0-9a-f]{64}")
                or not _scope(value["scope"])
                or not _limits(value["per_task"])
                or not _limits(value["total"])
                or any(value["per_task"][key] > value["total"][key] for key in LIMITS)
                or any(value["per_task"][key] > PER_TASK_MAX[key] for key in LIMITS)
                or not _positive(value["issued"])
                or not _positive(value["expires"])
                or value["expires"] <= value["issued"]
            ):
                raise ValueError("Invalid or already enrolled repository policy.")
        elif kind == "repository-cancel":
            from emuru.projects.coder.coder_journal import history, reservation

            attempt = value.get("attempt")
            grant = reservation(records, attempt) or next(
                (
                    r
                    for r in records
                    if r["kind"]
                    in {
                        "repository-preview",
                        "repository-intent",
                        "repository-intent-prepared",
                    }
                    and r["attempt"] == attempt
                ),
                None,
            )
            policy = next(
                (r for r in records if grant and r["generation"] == grant["policy"]),
                None,
            )
            if (
                fields != CONTROL | {"attempt"}
                or not grant
                or grant["repository"] != repository
                or any(value[key] != policy[key] for key in ("owner", "bot"))
                or any(r["kind"] == kind and r["attempt"] == attempt for r in records)
                or any(
                    r["kind"] == "repository-intent-refused" and r["attempt"] == attempt
                    for r in records
                )
                or any(r["phase"] == "finished" for r in history(records, attempt))
            ):
                raise ValueError(
                    "Repository cancellation must bind an unfinished owner attempt."
                )
        elif (
            fields != CONTROL | {"policy"}
            or active is None
            or type(value["policy"]) is not int
            or any(value[key] != active[key] for key in ("owner", "bot"))
            or value["policy"] != active["generation"]
        ):
            raise ValueError("Repository revocation must bind the active owner policy.")
        return

    if (
        fields
        != {
            "policy",
            "attempt",
            "head",
            "scope",
            "limits",
            "issued",
            "expires",
            "boot_id",
            "deadline_ns",
        }
        | ({"intent"} if "intent" in value else set())
        or active is None
        or type(value["policy"]) is not int
        or value["policy"] != active["generation"]
        or not _token(value["attempt"], "[0-9a-f]{32}")
        or not _token(value["head"], "(?:[0-9a-f]{40}|[0-9a-f]{64})")
        or not _scope(value["scope"])
        or any(set(value["scope"][key]) - set(active["scope"][key]) for key in SCOPE)
        or not _limits(value["limits"])
        or value["limits"]["runs"] != 1
        or not _positive(value["issued"])
        or not _positive(value["expires"])
        or not _token(value["boot_id"], "[0-9a-f-]{36}")
        or not _positive(value["deadline_ns"])
        or not active["issued"]
        <= value["issued"]
        < value["expires"]
        <= active["expires"]
        or value["expires"] - value["issued"] > value["limits"]["seconds"]
    ):
        raise ValueError("Repository reservation exceeds active policy.")
    if "intent" in value:
        intent = value["intent"]
        matching = next(
            (
                r
                for r in records
                if r["kind"] == "repository-intent" and r["attempt"] == value["attempt"]
            ),
            None,
        )
        if (
            not matching
            or any(
                matching[k] != value[k]
                for k in ("intent", "repository", "policy", "scope")
            )
            or matching.get("baseline", value["head"]) != value["head"]
            or stopped(records, value)
            or type(intent) is not dict
            or set(intent)
            not in (
                {"owner", "bot", "update", "request", "goal"},
                {"owner", "bot", "update", "request", "goal", "session"},
            )
            or any(intent[k] != active[k] for k in ("owner", "bot"))
            or type(intent["update"]) is not int
            or intent["update"] < 0
            or not _token(intent["request"], "[0-9a-f]{32}")
            or not isinstance(intent["goal"], str)
            or not 0 < len(intent["goal"].encode()) <= MAX_GOAL_BYTES
            or any(
                r["kind"] == kind
                and r.get("intent", {}).get("request") == intent["request"]
                for r in records
            )
        ):
            raise ValueError("Repository intent receipt invalid or already used.")
    spent = [r for r in records if r["kind"] == kind and r["policy"] == value["policy"]]
    if any(r.get("attempt") == value["attempt"] for r in records if r["kind"] == kind):
        raise ValueError("Repository attempt already reserved.")
    for key, amount in value["limits"].items():
        if (
            amount > active["per_task"][key]
            or amount + sum(r["limits"][key] for r in spent) > active["total"][key]
        ):
            raise ValueError("Repository budget exhausted or per-task limit exceeded.")


def _response(kind, generation):
    if kind == "repository-policy":
        return f"Repository policy enrolled at generation {generation}."
    if kind == "repository-cancel":
        return f"Repository stop requested at generation {generation}. Awaiting teardown proof."
    return f"Repository policy revoked at generation {generation}."


def _commit(home, value, *, refuse_revoked=False, guard=None):
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if refuse_revoked and any(
            row["kind"] == "repository-revoke"
            and row["repository"] == value["repository"]
            for row in records
        ):
            raise ValueError("Edit authority for this repository was revoked.")
        revoke = value["kind"] in {"repository-revoke", "repository-cancel"}
        if "request" in value:
            for record in records:
                if record.get("request") == value["request"]:
                    if record.get("text_hash") != value["text_hash"]:
                        raise ValueError(
                            "Control request identity reused with conflicting bytes."
                        )
                    return record
            value["response"] = _response(value["kind"], len(records) + 1)
        if not revoke:
            require_admission(records)
            if value["kind"] == "repository-policy":
                _catalogue_path(home, value["repository"], value["binding"])
                if _scope(value["scope"]):
                    try:
                        contracts = checks_catalogue(home, value["scope"]["checks"])
                    except FileNotFoundError:
                        if "checks_binding" in value:
                            raise
                    else:
                        binding = digest(contracts)
                        if value.get("checks_binding", binding) != binding:
                            raise ValueError("The approved check catalogue changed.")
                        value["checks_binding"] = binding
            else:
                active = _active(records, value["repository"])
                if active is None:
                    raise ValueError("Repository reservation exceeds active policy.")
                _catalogue_path(home, active["repository"], active["binding"])
                value["boot_id"] = supervisor.boot_id()
            value["issued"] = int(time.time())
            if value["kind"] == "repository-reservation":
                value["deadline_ns"] = (
                    time.monotonic_ns()
                    + value["expires"] * 1_000_000_000
                    - time.time_ns()
                )
        if guard is not None:
            guard(records)
        return supervisor._append(
            Path(home) / "emuru-projects/supervisor",
            records,
            size,
            value,
            emergency=revoke,
        )[0]


def _owner_control(home, text, owner, bot, request):
    """Commit exact command bytes after the caller authenticates the queue claim."""
    from emuru.projects.scout import unique_fields

    words = text.split(maxsplit=2)
    if len(words) != 3 or words[0].split("@", 1)[0] != "/project":
        raise ValueError("Repository control requires an exact policy or revocation.")
    command, raw = words[1:]
    try:
        supplied = json.loads(raw, object_pairs_hook=unique_fields)
    except RecursionError as error:
        raise ValueError("Repository control JSON nesting is too deep.") from error
    if type(supplied) is not dict:
        raise ValueError("Repository control requires a JSON object.")
    if command == "repository-enroll" and set(supplied) == {
        "repository",
        "binding",
        "scope",
        "per_task",
        "total",
        "expires",
    }:
        if not _token(supplied["repository"], r"[a-z][a-z0-9_-]{0,63}"):
            raise ValueError("Invalid repository identity.")
        record = {"kind": "repository-policy", **supplied}
    elif command == "repository-revoke" and set(supplied) == {"repository", "policy"}:
        record = {"kind": "repository-revoke", **supplied}
    elif command == "repository-cancel" and set(supplied) == {"repository", "attempt"}:
        record = {"kind": "repository-cancel", **supplied}
    else:
        raise ValueError("Repository control requires exact policy fields.")
    fact = _commit(
        home,
        {
            **record,
            "owner": owner,
            "bot": bot,
            "request": request,
            "text_hash": hashlib.sha256(text.encode()).hexdigest(),
        },
    )
    return fact["response"]


def reserve(
    home, *, repository, policy, attempt, head, scope, limits, expires, intent=None
):
    if not _positive(expires):
        raise ValueError("Invalid repository grant expiry.")
    record = _commit(
        home,
        {
            "kind": "repository-reservation",
            "repository": repository,
            "policy": policy,
            "attempt": attempt,
            "head": head,
            "scope": scope,
            "limits": limits,
            "expires": expires,
            **({"intent": intent} if intent is not None else {}),
        },
    )
    return digest(record)


def stopped(records, task):
    attempt = task["attempt"]
    if any(
        r["kind"] == "repository-cancel" and r["attempt"] == attempt for r in records
    ):
        return True
    intent = task.get("intent")
    if intent is None:
        return False
    submission = next(
        (
            r
            for r in records
            if r["kind"]
            in {"repository-preview", "repository-intent", "repository-intent-prepared"}
            and r["attempt"] == attempt
        ),
        None,
    )
    return submission is not None and any(
        r["kind"] == "repository-stop"
        and r["generation"] > submission["generation"]
        and (r["owner"], r["bot"]) == (intent["owner"], intent["bot"])
        for r in records
    )


def validate_stop(value, records):
    if (
        set(value)
        != {
            "kind",
            "schema",
            "generation",
            "previous",
            "owner",
            "bot",
            "request",
            "text_hash",
        }
        or not _positive(value["owner"])
        or not _positive(value["bot"])
        or not _token(value["request"], "[0-9a-f]{32}")
        or not _token(value["text_hash"], "[0-9a-f]{64}")
        or any(r.get("request") == value["request"] for r in records)
    ):
        raise ValueError("Invalid repository owner stop receipt.")


def owner_stop(home, vault, text, owner, bot, request, update):
    from emuru.projects.coder.coder_journal import history
    from emuru.projects.supervisor_controls import authenticate

    authenticate(home, vault, text, owner, bot, request, update)
    if text.split()[0].split("@")[0].casefold() != "/stop" or len(text.split()) != 1:
        raise ValueError("Repository stop requires a direct owner stop command.")
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        work = [
            r
            for r in records
            if (
                r["kind"] in {"repository-intent", "repository-intent-prepared"}
                or (r["kind"] == "repository-preview" and "destination" in r)
            )
            and (r["intent"]["owner"], r["intent"]["bot"]) == (owner, bot)
            and not stopped(records, r)
            and not any(
                e["phase"] == "finished" for e in history(records, r["attempt"])
            )
            and not any(
                e["kind"] == "repository-intent-refused"
                and e["attempt"] == r["attempt"]
                for e in records
            )
            and _active(records, r["repository"]) is not None
        ]
        if not work:
            return False
        supervisor._append(
            Path(home) / "emuru-projects/supervisor",
            records,
            size,
            {
                "kind": "repository-stop",
                "owner": owner,
                "bot": bot,
                "request": request,
                "text_hash": hashlib.sha256(text.encode()).hexdigest(),
            },
            emergency=True,
        )
    return True


def require_reservation(records, attempt, grant_digest):
    require_admission(records)
    grant = next(
        (
            r
            for r in records
            if r["kind"] == "repository-reservation" and r["attempt"] == attempt
        ),
        None,
    )
    if grant is not None:
        policy = _active(records, grant["repository"])
        if (
            not stopped(records, grant)
            and digest(grant) == grant_digest
            and policy is not None
            and policy["generation"] == grant["policy"]
            and grant["issued"] <= time.time() < grant["expires"]
            and supervisor.boot_id() == grant["boot_id"]
            and time.monotonic_ns() < grant["deadline_ns"]
        ):
            return grant
    raise ValueError("Repository reservation missing, expired, revoked or changed.")


def export_reservation(home, staging_root, attempt, grant_digest):
    """Publish an immutable selected-blob snapshot for a bound attempt."""

    def authorized_root():
        with supervisor._locked(home) as (parent, size, marker):
            records, _ = supervisor._records(parent, size, marker)
            grant = require_reservation(records, attempt, grant_digest)
            policy = _active(records, grant["repository"])
            repo = repository_source(home, grant["repository"], policy["binding"])
            return grant, repo, attempt_ref(home, repo, records, grant)

    grant, repo, ref = authorized_root()
    staging_root = private_path(staging_root)
    with directory(staging_root) as parent:
        private_directory(parent)
    repo = private_path(repo)
    with directory(repo), directory(repo / ".git"):
        pass
    if staging_root.is_relative_to(repo):
        raise ValueError("Repository staging must be outside the checkout.")
    destination = staging_root / attempt
    if destination.exists() or destination.is_symlink():
        raise ValueError("Repository attempt snapshot already exists.")
    files = sorted(set(grant["scope"]["read"]) - set(grant["scope"]["create"]))
    with tempfile.TemporaryDirectory(dir=staging_root) as temporary:
        stage = Path(temporary) / "snapshot"
        stage.mkdir(mode=0o700)
        snapshot(
            {
                "repository": grant["repository"],
                "path": str(repo),
                "baseline": grant["head"],
                "files": files,
                "timeout_seconds": grant["limits"]["seconds"],
            },
            stage,
            baseline_ref=ref,
        )
        for target in grant["scope"]["create"]:
            if git(repo, "ls-tree", "-z", "--full-tree", grant["head"], "--", target):
                raise ValueError("Repository creation target already exists.")
        with supervisor._locked(home) as (parent, size, marker):
            records, _ = supervisor._records(parent, size, marker)
            require_reservation(records, attempt, grant_digest)
            policy = _active(records, grant["repository"])
            if repository_source(home, grant["repository"], policy["binding"]) != repo:
                raise ValueError("Repository catalogue changed during export.")
            if (
                git(
                    repo,
                    "rev-parse",
                    "--verify",
                    attempt_ref(home, repo, records, grant),
                )
                .decode()
                .strip()
                != grant["head"]
            ):
                raise ValueError("Repository baseline changed during export.")
            stage.rename(destination)
    return destination
