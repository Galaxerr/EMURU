import hashlib
import json
import re
import time
from pathlib import Path

from emuru.projects import github_app, repository_destination, supervisor_lifecycle
from emuru.projects.coder import coder_authority as authority
from emuru.projects.repository_publication import working_branch
from emuru.projects.scout import digest, encoded, unique_fields
from emuru.vault.mutations import (
    _read_database,
    _read_private,
    directory,
    private_directory,
    publish_note,
)


def preset(home):
    try:
        value = json.loads(
            _read_private(Path(home) / "emuru-projects/repository-setup.json", 32768),
            object_pairs_hook=unique_fields,
        )
    except FileNotFoundError:
        return None
    if (
        type(value) is not dict
        or value.keys() != {"branch", "scope", "per_task", "total", "seconds"}
        or not authority._scope(value["scope"])
        or set(value["scope"]["read"]) - set(value["scope"]["create"]) != {"README.md"}
        or not value["scope"]["checks"]
        or not value["scope"]["providers"]
        or not authority._limits(value["per_task"])
        or not authority._limits(value["total"])
        or any(
            value["per_task"][key]
            > min(value["total"][key], authority.PER_TASK_MAX[key])
            for key in authority.LIMITS
        )
        or type(value["seconds"]) is not int
        or not 1 <= value["seconds"] <= 7 * 86400
    ):
        raise ValueError("The repository setup preset is invalid.")
    working_branch(value["branch"])
    contracts = authority.checks_catalogue(home, value["scope"]["checks"])
    return value | {"checks_binding": digest(contracts)}


def local_name(name):
    slug = name.casefold()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", slug):
        raise ValueError(
            "Choose a repository name beginning with a letter, using letters, numbers, dashes, or underscores."
        )
    return slug


def destination(home, repository, owner, bot):
    try:
        with _read_database(Path(home) / "emuru-telegram/queue.sqlite3") as db:
            row = db.execute(
                """SELECT payload,id FROM repository_prompts
                WHERE kind='create' AND decision='a' AND owner=? AND bot=?
                AND lower(json_extract(payload,'$.name'))=?
                AND json_type(payload,'$.repository_id')='integer'
                AND json_type(payload,'$.setup')='object'
                ORDER BY source_update LIMIT 1""",
                (owner, bot, repository),
            ).fetchone()
    except FileNotFoundError:
        return None
    if row is not None:
        return json.loads(row[0]) | {"approval": row[1]}
    return None


def require_managed_policy(managed, policy, owner, bot, *, expired=False):
    if managed.get("setup_revoked"):
        raise ValueError("Edit authority for this repository was revoked.")
    if (
        policy is None
        or policy.get("setup", policy["request"]) != managed["approval"]
        or (policy["owner"], policy["bot"]) != (owner, bot)
        or ("setup" not in policy and policy["expires"] != managed["setup_expires"])
        or policy["issued"] > time.time()
        or not expired
        and policy["expires"] <= time.time()
    ):
        raise ValueError("The managed repository enrollment is no longer active.")


def require_renewable_setup(home, managed, policy):
    setup = managed["setup"]
    if preset(home) != setup or any(
        policy[key] != setup[key]
        for key in ("scope", "per_task", "total", "checks_binding")
    ):
        raise ValueError("The approved repository scope, limits, or checks changed.")


def renew(home, repository, managed, policy, intent, deadline, baseline):
    from emuru.projects.coder.coder_intent import selected_head

    owner, bot = intent["owner"], intent["bot"]
    branch = managed["setup"]["branch"]

    def guard(records):
        if authority._active(records, repository) != policy:
            raise ValueError("The expired managed repository grant changed.")
        if destination(home, repository, owner, bot) != managed:
            raise ValueError("The approved managed setup changed.")
        require_managed_policy(managed, policy, owner, bot, expired=True)
        require_renewable_setup(home, managed, policy)
        if selected_head(home, policy, branch) != baseline:
            raise ValueError("The managed baseline changed after verification.")
        if time.monotonic() >= deadline:
            raise ValueError("The edit request expired during grant renewal.")

    return authority._commit(
        home,
        {
            "kind": "repository-policy",
            "repository": repository,
            "owner": owner,
            "bot": bot,
            "request": intent["request"],
            "text_hash": hashlib.sha256(intent["goal"].encode()).hexdigest(),
            "setup": managed["approval"],
            "branch": branch,
            "binding": policy["binding"],
            "scope": policy["scope"],
            "per_task": policy["per_task"],
            "total": policy["total"],
            "checks_binding": policy["checks_binding"],
            "expires": int(time.time()) + managed["setup"]["seconds"],
        },
        refuse_revoked=True,
        guard=guard,
    )


def policy_state(home, repository, approval):
    records = supervisor_lifecycle.snapshot(home)
    if any(
        row["kind"] == "repository-revoke" and row["repository"] == repository
        for row in records
    ):
        raise ValueError("Edit authority for this repository was revoked.")
    active = authority._active(records, repository)
    if active is not None and (
        active.get("setup", active["request"]) != approval
        or active["expires"] <= time.time()
    ):
        raise ValueError("The repository has a different or expired enrollment.")
    return active


def complete(home, report, payload, approval, owner, bot):
    name = payload["name"]
    repository_id = payload["repository_id"]
    if (
        report["status"] != "created"
        or report["repository"] != f"{github_app.OWNER}/{name}"
        or report["repository_id"] != repository_id
        or type(repository_id) is not int
        or repository_id <= 0
    ):
        raise ValueError(
            "GitHub repository identity or Contents access could not be verified."
        )
    repository = local_name(name)
    setup = payload["setup"]
    expires = payload["setup_expires"]
    if payload.get("setup_revoked"):
        raise ValueError("The approved edit setup is no longer active.")
    active = policy_state(home, repository, approval)
    if active and "setup" in active:
        require_managed_policy(payload | {"approval": approval}, active, owner, bot)
        require_renewable_setup(home, payload, active)
        if authority.repository_source(home, repository, active["binding"]) != (
            Path(home) / "emuru-projects/managed-repositories" / str(repository_id)
        ):
            raise ValueError("The managed checkout identity changed.")
        return repository
    if expires <= time.time():
        raise ValueError("The approved edit setup is no longer active.")
    if (
        digest(authority.checks_catalogue(home, setup["scope"]["checks"]))
        != setup["checks_binding"]
    ):
        raise ValueError("The approved check catalogue changed.")
    project_dir = Path(home) / "emuru-projects"
    managed = project_dir / "managed-repositories"
    managed.mkdir(mode=0o700, exist_ok=True)
    checkout = managed / str(repository_id)
    catalogue = project_dir / "repository-catalogue.json"
    try:
        before = _read_private(catalogue, 32768)
    except FileNotFoundError:
        before = None
    entries = json.loads(before or b"{}", object_pairs_hook=unique_fields)
    if type(entries) is not dict or entries.get(repository, str(checkout)) != str(
        checkout
    ):
        raise ValueError(
            "The repository name is already assigned to a different checkout."
        )
    repository_destination.initialize(home, checkout, repository, "git", approval)
    binding = digest([repository, str(checkout)])
    if entries.get(repository) is None:
        entries[repository] = str(checkout)
        with directory(project_dir) as folder:
            private_directory(folder)
            publish_note(folder, catalogue.name, encoded(entries), before=before)
    if active is None:
        authority._commit(
            home,
            {
                "kind": "repository-policy",
                "owner": owner,
                "bot": bot,
                "request": approval,
                "text_hash": hashlib.sha256(encoded(payload["setup"])).hexdigest(),
                "repository": repository,
                "binding": binding,
                "scope": setup["scope"],
                "checks_binding": setup["checks_binding"],
                "per_task": setup["per_task"],
                "total": setup["total"],
                "expires": expires,
            },
            refuse_revoked=True,
        )
    active = policy_state(home, repository, approval)
    if active is None or active["binding"] != binding:
        raise ValueError("The managed checkout has no active edit authority.")
    authority.bound_checks(home, active)
    return repository
