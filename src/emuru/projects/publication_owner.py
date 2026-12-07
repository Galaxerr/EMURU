"""Authenticated owner adapter for reviewed repository publication."""

import base64
import hashlib
import os
import re
import time
from pathlib import Path
from subprocess import SubprocessError

from emuru.projects import repository_setup
from emuru.projects.coder import coder_authority as authority
from emuru.projects.coder.coder_journal import (
    NATIVE_ENGINE,
    Journal,
    history,
    require_native_evidence,
    reservation,
    transaction,
)
from emuru.projects.coder.coder_scope import candidate
from emuru.projects.publication_service import call
from emuru.projects.repository_destination import baseline_ref, managed_ref, read_choice
from emuru.projects.repository_publication import (
    MAX_RECONCILIATION_PACK,
    ZERO,
    PublicationError,
    require,
)
from emuru.projects.scout import MAX_FILE_BYTES, digest, git, selected_path
from emuru.projects.supervisor_lifecycle import require_admission
from emuru.telegram.queue import confirmed_repository_claim
from emuru.vault import mutations
from emuru.vault.mutations import _read_private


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
    return binding, {name: after[name] for name in changed}, patch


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


def destination(home, records, attempt, owner, bot):
    grant = reservation(records, attempt)
    if grant is None:
        raise PublicationError(
            "I need a completed reviewed change to prepare publication."
        )
    repository = grant["repository"]
    managed = repository_setup.destination(home, repository, owner, bot)
    if managed is None:
        require(
            repository == os.environ.get("EMURU_PUBLICATION_REPOSITORY"),
            "GitHub App publication is disabled for this repository.",
        )
        return repository, {}
    policy = authority._active(records, repository)
    repository_setup.require_managed_policy(managed, policy, owner, bot)
    return repository, {
        "created": {"name": managed["name"], "repository_id": managed["repository_id"]}
    }


def check_branch(home, repository, owner, bot, branch):
    managed = repository_setup.destination(home, repository, owner, bot)
    target = {"kind": "check-branch", "branch": branch}
    if managed:
        target["created"] = {
            "name": managed["name"],
            "repository_id": managed["repository_id"],
        }
        reconcile_managed_branch(home, repository, managed, target, owner, bot)
        return
    else:
        require(
            repository == os.environ.get("EMURU_PUBLICATION_REPOSITORY"),
            "Publication is unavailable for this repository.",
        )
    require(
        call(target) == {"status": "permitted"},
        "The working branch could not be verified.",
    )


def reconcile_managed_branch(
    home, repository, managed, target, owner, bot, *, renew_generation=None
):
    branch = target["branch"]
    expected_path = (
        Path(home)
        / "emuru-projects/managed-repositories"
        / str(managed["repository_id"])
    )

    def selection(records):
        require_admission(records)
        policy = authority._active(records, repository)
        repository_setup.require_managed_policy(
            managed, policy, owner, bot, expired=renew_generation is not None
        )
        require(
            policy.get("branch", branch) == branch,
            "The requested branch is outside the approved managed grant.",
        )
        if renew_generation is not None:
            require(
                policy["generation"] == renew_generation
                and policy["expires"] <= time.time()
                and managed["setup"]["branch"] == branch
                and repository_setup.destination(home, repository, owner, bot)
                == managed,
                "The approved repository, branch, or edit grant changed.",
            )
        repo = authority.repository_source(home, repository, policy["binding"])
        choice = read_choice(home, repository)
        require(
            repo == expected_path
            and choice
            and choice["request"] == managed["approval"],
            "The managed checkout identity changed.",
        )
        ref = baseline_ref(home, repo, repository, branch)
        return ref, git(
            repo, "rev-parse", "--verify", f"{ref}^{{commit}}"
        ).decode().strip()

    try:
        with transaction(home) as (records, _):
            ref, baseline = selection(records)
        result = call(
            target
            | {"baseline": baseline, "owner": owner, "bot": bot}
            | ({"verify_write": True} if renew_generation is not None else {})
        )
        if result == {"status": "permitted"}:
            if renew_generation is not None:
                with transaction(home) as (records, _):
                    require(
                        selection(records) == (ref, baseline),
                        "The managed checkout changed during reconciliation.",
                    )
            return baseline
        commit, payload = result.get("commit"), result.get("pack")
        require(
            result.get("status") == "permitted"
            and isinstance(commit, str)
            and re.fullmatch(r"[a-f0-9]{40}", commit)
            and isinstance(payload, str)
            and len(payload) <= 4 * ((MAX_RECONCILIATION_PACK + 2) // 3),
            "The managed repository update is invalid.",
        )
        pack = base64.b64decode(payload, validate=True)
        with transaction(home, write=True) as (records, _):
            require(
                selection(records) == (ref, baseline),
                "The managed checkout changed during reconciliation.",
            )
            git(
                expected_path,
                "index-pack",
                "--stdin",
                "--strict",
                f"--max-input-size={MAX_RECONCILIATION_PACK}",
                data=pack,
            )
            require(
                git(expected_path, "rev-list", "--parents", "-n1", commit)
                .decode()
                .split()
                == [commit, baseline],
                "The verified commit does not directly extend the managed baseline.",
            )
            git(
                expected_path,
                "update-ref",
                "--no-deref",
                managed_ref(branch),
                commit,
                ZERO if ref == "HEAD" else baseline,
            )
        return commit
    except SubprocessError as error:
        raise PublicationError(
            "The managed checkout could not be reconciled."
        ) from error


def require_managed_branch(records, attempt, branch, target):
    if target:
        require(
            any(
                row["kind"] == "repository-intent"
                and row["attempt"] == attempt
                and row.get("branch") == branch
                for row in records
            ),
            "Publication must use the branch selected for the managed edit.",
        )


def prepare_push(home, attempt, branch, owner, bot, request):
    with transaction(home) as (records, _):
        repository, target = destination(home, records, attempt, owner, bot)
        require_managed_branch(records, attempt, branch, target)
        binding, changes, patch = reviewed(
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
        | target
    ) | {"patch": patch}


def approve_push(home, identifier, owner, bot, request, guard):
    preview = call(
        {"kind": "lookup", "identifier": identifier, "owner": owner, "bot": bot}
    )
    with transaction(home) as (records, _):
        repository, target = destination(home, records, preview["attempt"], owner, bot)
        if target:
            require(
                preview["repository_id"] == target["created"]["repository_id"],
                "The approved repository identity changed.",
            )
            require_managed_branch(
                records, preview["attempt"], preview["branch"], target
            )
        binding, changes, _ = reviewed(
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


def revision_plan(home, attempt, owner, bot):
    with transaction(home) as (records, _):
        repository, _ = destination(home, records, attempt, owner, bot)
        reviewed(home, records, attempt, owner, bot, repository)
        grant = reservation(records, attempt)
        original = next(
            record
            for record in records
            if record["kind"] == "repository-intent" and record["attempt"] == attempt
        )
        return (
            {"repository": repository, "scope": grant["scope"]},
            grant["policy"],
            original["native_session"],
            grant["intent"]["goal"],
        )


def command(home, vault, text, owner, bot):
    request = confirmed_request(home, vault, text, owner, bot)
    first, _, rest = text.partition("\n")
    fields = first.split()
    action = fields[1]
    lookup = {"owner": owner, "bot": bot}
    if action == "publish-status" and len(fields) == 3 and not rest:
        return call({"kind": "status", "identifier": fields[2]} | lookup)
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

        return approve_push(home, fields[2], owner, bot, request, still_confirmed)
    if action == "publish-push" and len(fields) == 4 and not rest:
        return prepare_push(home, fields[2], fields[3], owner, bot, request)
    raise PublicationError(
        "Use /project publish-push <attempt> <branch> or /project publish-status <preview-digest>."
    )


def render(result, *, confirmation=True):
    target = f"{result['repository']} on {result['branch']}"
    if result["status"] == "published":
        receipt = result.get("receipt") or {}
        commit = receipt.get("commit", "")
        repository = result["repository"]
        if (
            commit == result.get("commit")
            and re.fullmatch(r"[a-f0-9]{40}", commit)
            and re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII)
        ):
            url = f"https://github.com/{repository}/commit/{commit}"
            if confirmation:
                return f"I applied the accepted diff to the repository, boss! You can check out the changes here: {url}"
            return f"The changes are published to {target}. {url}"
    if result["status"] == "preview":
        return f"The proposal for {target} is waiting for approval."
    return f"I couldn’t confirm publication to {target}. I’ll pause further writes while the result is uncertain."
