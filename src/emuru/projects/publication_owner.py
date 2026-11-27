"""Authenticated owner adapter for reviewed repository publication."""

import hashlib
import json
import os
import re
import time
from pathlib import Path

from emuru.projects import repository_authority as authority
from emuru.projects.coder_runtime import _read_private
from emuru.projects.publication_service import call
from emuru.projects.repository_destination import read_choice
from emuru.projects.repository_dispatch import candidate
from emuru.projects.repository_lifecycle import (
    NATIVE_ENGINE,
    Journal,
    history,
    require_native_evidence,
    reservation,
    transaction,
)
from emuru.projects.repository_publication import PublicationError, require
from emuru.projects.scout import MAX_FILE_BYTES, digest, git, selected_path
from emuru.projects.supervisor_lifecycle import require_admission
from emuru.telegram.queue import confirmed_repository_claim
from emuru.vault import mutations


def reviewed(home, records, attempt, owner, bot, repository, *, files=False):
    require_admission(records)
    require(
        re.fullmatch(r"[0-9a-f]{32}", attempt),
        "Use the verified repository attempt ID.",
    )
    events = history(records, attempt)
    grant = reservation(records, attempt)
    require(
        grant is not None
        and grant["repository"] == repository
        and (grant.get("intent", {}).get("owner"), grant.get("intent", {}).get("bot"))
        == (owner, bot)
        and not authority.stopped(records, grant)
        and events
        and events[0]["engine"] == NATIVE_ENGINE
        and events[-1]["phase"] == "finished"
        and events[-1]["outcome"] == "completed",
        "Publication requires a completed native proposal and current owner enrollment.",
    )
    policy = authority._active(records, repository)
    require(
        policy is not None
        and policy["generation"] == grant["policy"]
        and policy["issued"] <= time.time() < policy["expires"],
        "Publication enrollment expired or was revoked.",
    )
    evidence_id = events[-1]["evidence"]
    report = Journal(home).read_evidence(attempt, evidence_id)
    require_native_evidence(grant, authority.bound_checks(home, policy), report)
    binding = {
        "attempt": attempt,
        "owner": owner,
        "bot": bot,
        "evidence": evidence_id,
        "baseline": grant["head"],
        "policy": policy["generation"],
        "policy_expires": policy["expires"],
        "seed": None,
    }
    choice = read_choice(home, repository)
    require(
        choice is None or choice["mode"] == "git",
        "Local-only proposals cannot be published.",
    )
    if choice and choice["baseline"] == grant["head"]:
        source = authority.repository_source(home, repository, policy["binding"])
        binding["seed"] = {
            "repository": repository,
            "commit": git(source, "cat-file", "commit", grant["head"]).decode(),
        }
    if not files:
        return binding, {}
    workspace = home / "emuru-projects/repository-results" / attempt
    require(
        str(workspace) == report["workspace"], "Reviewed workspace identity changed."
    )
    source = authority.repository_source(home, repository, policy["binding"])
    created = set(grant["scope"]["create"])
    after = {}
    before = {}
    for name in grant["scope"]["read"]:
        path = selected_path(name)
        if name not in created:
            before[name] = git(source, "show", f"{grant['head']}:{path}").decode()
        if name not in created or name in report["changed"]:
            after[name] = _read_private(workspace / path, MAX_FILE_BYTES).decode()
    changed, patch = candidate(before, after, grant["scope"])
    require(
        (changed, patch, digest(after))
        == (report["changed"], report["patch"], report["candidate"]),
        "Reviewed workspace bytes differ from verified evidence.",
    )
    return binding, {name: after[name] for name in changed}


def confirmed_request(home, vault, text, owner, bot):
    request = mutations.authenticated_request(home, vault, read_only=True)
    with mutations._read_database(home / "emuru-mutations/mutations.sqlite") as db:
        identity = db.execute(
            "SELECT owner,bot,vault,text_hash FROM owner_requests WHERE id=?",
            (request,),
        ).fetchone()
        origin = db.execute(
            "SELECT queue_path,update_id FROM active_request WHERE request_id=?",
            (request,),
        ).fetchone()
    require(
        origin is not None
        and identity
        == (
            str(owner),
            str(bot),
            str(vault.resolve()),
            hashlib.sha256(text.encode()).hexdigest(),
        ),
        "Publication requires the authenticated private owner message.",
    )
    with mutations._read_database(Path(origin[0])) as queue:
        require(
            confirmed_repository_claim(queue, bot, origin[1], owner),
            "Publication requires an original private owner message.",
        )
    return request


def prepare_push(home, attempt, branch, owner, bot, request):
    repository = os.environ.get("EMURU_PUBLICATION_REPOSITORY")
    require(repository, "GitHub App publication is disabled.")
    with transaction(home) as (records, _):
        binding, changes = reviewed(
            home, records, attempt, owner, bot, repository, files=True
        )
    return call(
        {
            "kind": "preview",
            "binding": binding,
            "target": {"operation": "push", "branch": branch},
            "changes": changes,
            "request": request,
        }
    )


def approve_push(home, identifier, owner, bot, request, guard):
    repository = os.environ.get("EMURU_PUBLICATION_REPOSITORY")
    require(repository, "GitHub App publication is disabled.")
    preview = call(
        {"kind": "lookup", "identifier": identifier, "owner": owner, "bot": bot}
    )
    # Hold the supervisor read lock through the irreversible boundary.
    with transaction(home) as (records, _):
        binding, changes = reviewed(
            home, records, preview["attempt"], owner, bot, repository, files=True
        )
        require(
            preview["operation"] == "push"
            and digest(changes) == preview["changes_sha256"],
            "Current reviewed bytes differ from the publication preview.",
        )
        return call(
            {
                "kind": "approve",
                "identifier": identifier,
                "binding": binding,
                "request": request,
                "ci_disabled": True,
            },
            guard=guard,
        )


def command(home, vault, text, owner, bot):
    repository = os.environ.get("EMURU_PUBLICATION_REPOSITORY")
    require(repository, "GitHub App publication is disabled.")
    request = confirmed_request(home, vault, text, owner, bot)
    first, _, rest = text.partition("\n")
    fields = first.split()
    action = fields[1]
    lookup = {"owner": owner, "bot": bot}
    if action == "publish-status" and len(fields) == 3 and not rest:
        return render(call({"kind": "status", "identifier": fields[2]} | lookup))
    if action == "publish-approve" and len(fields) == 4 and not rest:
        require(
            fields[3] == "ci-disabled",
            "Confirm privileged CI is disabled.",
        )

        def still_confirmed():
            require(
                confirmed_request(home, vault, text, owner, bot) == request,
                "Publication approval is no longer active.",
            )

        return render(
            approve_push(home, fields[2], owner, bot, request, still_confirmed)
        )
    if action == "publish-push" and len(fields) == 4 and not rest:
        return prepare_push(home, fields[2], fields[3], owner, bot, request)
    raise PublicationError(
        "Use /project publish-push <attempt> <branch> or /project publish-status <preview-digest>."
    )


def render(result):
    details = {
        key: result[key]
        for key in (
            "status",
            "operation",
            "repository",
            "repository_id",
            "actor",
            "branch",
            "commit",
            "evidence",
        )
    }
    if result["operation"] == "push":
        details["expected"] = result["expected"]
        if "default" in result:
            details["default"] = result["default"]
    else:
        details.update({key: result[key] for key in ("base", "title", "body")})
    if result["receipt"]:
        details["receipt"] = result["receipt"]
    for key in ("base_commit", "http", "recovery_of", "recovery_claim"):
        if result.get(key) is not None:
            details[key] = result[key]
    details["id"] = result["id"]
    message = json.dumps(details, ensure_ascii=False, indent=2)
    if result["status"] == "preview" and result["operation"] == "push":
        message += (
            f"\nAfter verifying privileged CI is disabled, send within five minutes:\n"
            f"/project publish-approve {result['id']} ci-disabled"
        )
    elif result["status"] == "uncertain" and result["operation"] == "push":
        message += f"\nRemote result unconfirmed. Check /project publish-status {result['id']}."
    return message
