"""Admit model-proposed repository work only from acknowledged owner turns."""

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from subprocess import SubprocessError

from emuru.projects import repository_authority as authority
from emuru.projects import supervisor
from emuru.projects.repository_lifecycle import (
    BaselineChanged,
    reservation,
    transaction,
)
from emuru.projects.reviewer import unique_fields
from emuru.projects.scout import digest, encoded, git
from emuru.projects.supervisor_lifecycle import fenced, require_admission
from emuru.telegram.queue import REPOSITORY_CONFIRM as CONFIRM
from emuru.telegram.queue import confirmed_repository_claim
from emuru.vault import mutations

KIND = "repository-intent"
PREVIEW = "repository-preview"
PREPARED = "repository-intent-prepared"
PLAN = {"repository", "scope"}
INTENT = {"owner", "bot", "update", "request", "goal"}


def validate_record(value, records, *, before_card=False):
    if (
        set(value)
        != authority.HEADER
        | {"attempt", "intent", "scope", "policy"}
        | (set() if before_card else {"task"})
        | ({"baseline"} if "baseline" in value else set())
        | ({"native_session"} if "native_session" in value else set())
        | (value.keys() & {"context", "confirmation", "destination"})
        or ("destination" in value and not isinstance(value["destination"], str))
        or (
            "context" in value
            and (
                not isinstance(value["context"], str)
                or not 0 < len(value["context"].encode()) <= authority.MAX_GOAL_BYTES
            )
        )
        or (
            "native_session" in value
            and not authority._token(value["native_session"], r"[a-zA-Z0-9_-]{1,100}")
        )
        or (
            "baseline" in value
            and not authority._token(value["baseline"], "(?:[0-9a-f]{40}|[0-9a-f]{64})")
        )
        or not authority._token(value["repository"], r"[a-z][a-z0-9_-]{0,63}")
        or not authority._token(value["attempt"], "[0-9a-f]{32}")
        or (
            not before_card
            and not authority._token(value["task"], r"[a-zA-Z0-9_-]{1,64}")
        )
        or not authority._scope(value["scope"])
        or (value["kind"] == PREPARED and "baseline" not in value)
        or type(value["intent"]) is not dict
        or set(value["intent"]) not in (INTENT, INTENT | {"session"})
    ):
        raise ValueError("Invalid repository intent receipt.")
    if value["kind"] == PREVIEW:
        if (
            any(key in value for key in ("confirmation", "baseline", "context"))
            or "native_session" not in value
        ):
            raise ValueError("Invalid repository preview.")
        if any(
            r["kind"] == PREVIEW and r["attempt"] == value["attempt"] for r in records
        ):
            raise ValueError("Repository preview already exists.")
    else:
        preview = pending_preview(records, value["attempt"])
        if preview is not None:
            confirmation = value.get("confirmation")
            if (
                type(confirmation) is not dict
                or set(confirmation) != {"request", "update", "preview"}
                or not authority._token(confirmation["request"], "[0-9a-f]{32}")
                or confirmation["request"] == value["intent"]["request"]
                or type(confirmation["update"]) is not int
                or confirmation["update"] <= value["intent"]["update"]
                or confirmation["preview"] != digest(preview)
                or preview.get("destination") != value.get("destination")
                or "context" in value
                or any(
                    value[key] != preview[key]
                    for key in (
                        "repository",
                        "policy",
                        "intent",
                        "scope",
                        "native_session",
                    )
                )
            ):
                raise ValueError(
                    "Repository intent requires confirmation of its exact preview."
                )
        elif "confirmation" in value:
            raise ValueError("Repository confirmation requires a bound preview.")
    intent = value["intent"]
    prepared = next(
        (
            r
            for r in records
            if r["kind"] == PREPARED and r["attempt"] == value["attempt"]
        ),
        None,
    )
    if prepared is not None and (
        before_card
        or value
        != submission(prepared)
        | {key: value[key] for key in ("schema", "generation", "previous", "task")}
    ):
        raise ValueError("Repository admission differs from its prepared intent.")
    policy = authority._active(records, value["repository"])
    scope = value["scope"]
    if (
        policy is None
        or type(value["policy"]) is not int
        or value["policy"] != policy["generation"]
        or any(intent[k] != policy[k] for k in ("owner", "bot"))
        or type(intent["update"]) is not int
        or intent["update"] < 0
        or not authority._token(intent["request"], "[0-9a-f]{32}")
        or (
            "session" in intent
            and (
                not isinstance(intent["session"], str)
                or not 0 < len(intent["session"]) <= 1024
            )
        )
        or not isinstance(intent["goal"], str)
        or not 0 < len(intent["goal"].encode()) <= authority.MAX_GOAL_BYTES
        or any(set(scope[key]) - set(policy["scope"][key]) for key in authority.SCOPE)
        or not scope["checks"]
        or len(scope["checks"]) > policy["per_task"]["checks"]
        or policy["per_task"]["model_iterations"] < 2
        or len(scope["providers"]) != 1
        or not (scope["write"] or scope["create"])
        or any(
            r["kind"] == KIND
            and (
                r["attempt"] == value["attempt"]
                or r["intent"]["request"] == intent["request"]
            )
            for r in records
        )
    ):
        raise ValueError(
            "Repository intent exceeds active owner policy or was already submitted."
        )


def intake(home, vault, text, owner, bot, request, update):
    """Refuse unacknowledged, replayed and command bytes before planning."""
    from emuru.projects.supervisor_controls import authenticate

    authenticate(home, vault, text, owner, bot, request, update)
    if mutations.authenticated_request(home, vault, read_only=True) != request:
        raise ValueError("Repository planning requires the live owner turn.")
    with mutations._read_database(Path(home) / "emuru-telegram/queue.sqlite3") as db:
        receipt = confirmed_repository_claim(db, bot, update, owner)
    if not receipt or text.startswith("/"):
        raise ValueError("Repository planning requires a delivered owner receipt.")
    return {
        "owner": owner,
        "bot": bot,
        "update": update,
        "request": request,
        "goal": text,
        **({"session": receipt[0]} if receipt[0] is not None else {}),
    }


def policies(records, owner, bot):
    now = time.time()
    return {
        value["repository"]: value["scope"]
        for value in records
        if value["kind"] == "repository-policy"
        and authority._active(records, value["repository"]) is value
        and (owner, bot) == (value["owner"], value["bot"])
        and now < value["expires"]
    }


def selected_head(home, policy):
    root = authority.repository_source(home, policy["repository"], policy["binding"])
    try:
        with mutations.directory(root), mutations.directory(root / ".git"):
            head = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    except SubprocessError as error:
        raise ValueError("Selected repository HEAD is unavailable.") from error
    if not authority._token(head, "(?:[0-9a-f]{40}|[0-9a-f]{64})"):
        raise ValueError("Selected repository HEAD has an unsupported object ID.")
    return head


def pending_preview(records, attempt):
    return next(
        (r for r in records if r["kind"] == PREVIEW and r["attempt"] == attempt),
        None,
    )


def confirmation_message(value):
    repository, attempt = value["repository"], value["attempt"]
    goal = json.dumps(value["intent"]["goal"])
    scope = json.dumps(value["scope"], sort_keys=True)
    if "destination" in value:
        command = f"/project {CONFIRM} {attempt} {digest(value)[:16]}"
        return (
            f"Create {repository} at {value['destination']} for {goal}? Scope: {scope}. "
            "Fresh local Git or isolated local directory, each seeded with README.md. "
            f"Choose one exact command:\n{command} git\n{command} directory\n{command} cancel\n"
            "Want a remote under Galaxerr? Create it yourself and select its App installation "
            "separately. Local enrollment and later publication each require separate authority."
        )
    return (
        f"Confirm repository work in {repository}.\n"
        f"Your original request: {goal}\n"
        f"Proposed scope: {scope}\n"
        "Confirm only if this request and repository are yours.\n"
        f"/project {CONFIRM} {attempt} {digest(value)[:16]}"
    )


def admit(
    home,
    vault,
    root,
    intent,
    plan,
    *,
    policy_generation,
    native_session,
    deadline,
    context=None,
    new_project=False,
):
    verified = intake(
        home,
        vault,
        intent["goal"],
        intent["owner"],
        intent["bot"],
        intent["request"],
        intent["update"],
    )
    if (
        verified != intent
        or type(plan) is not dict
        or set(plan) != PLAN
        or not authority._scope(plan["scope"])
    ):
        raise ValueError(
            "Repository intent must select one enrolled repository and task scope."
        )
    attempt = hashlib.sha256(("repository:" + intent["request"]).encode()).hexdigest()[
        :32
    ]
    value = {
        "kind": KIND,
        "repository": plan["repository"],
        "scope": plan["scope"],
        "attempt": attempt,
        "intent": verified,
        "native_session": native_session,
        "policy": policy_generation,
        **({"context": context} if context is not None else {}),
    }
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if time.monotonic() >= deadline or value["scope"]["providers"] != [
            os.environ.get("EMURU_REPOSITORY_PROVIDER")
        ]:
            raise ValueError(
                "Repository deadline or provider changed before admission."
            )
        if new_project:
            require_admission(records)
            policy = authority._active(records, value["repository"])
            if (
                not policy
                or policy["generation"] != policy_generation
                or policy["expires"] <= time.time()
            ):
                raise ValueError("Fresh destination policy unavailable.")
            path = authority._catalogue_path(
                home, value["repository"], policy["binding"]
            )
            with mutations.directory(path.parent) as parent:
                mutations.private_directory(parent)
                if os.path.lexists(path):
                    return "Project destination already exists. Choose a fresh destination."
            if set(plan["scope"]["read"]) - set(plan["scope"]["create"]) != {
                "README.md"
            }:
                raise ValueError(
                    "Fresh projects require README.md as the only baseline input."
                )
            preview, _ = supervisor._append(
                Path(home) / "emuru-projects/supervisor",
                records,
                size,
                value | {"kind": PREVIEW, "destination": str(path)},
            )
            return confirmation_message(preview)
        _admit(home, root, records, size, value)
    return f"Planning repository attempt {attempt}."


def confirm(home, vault, root, text, owner, bot, request, update):
    """Only a fresh original private owner command can promote a preview."""
    from emuru.projects.supervisor_controls import authenticate

    if not authority._token(request, "[0-9a-f]{32}"):
        raise ValueError("Invalid repository confirmation request.")
    authenticate(home, vault, text, owner, bot, request, update)
    with mutations._read_database(Path(home) / "emuru-telegram/queue.sqlite3") as db:
        if confirmed_repository_claim(db, bot, update, owner) is None:
            raise ValueError("Repository confirmation requires a direct owner message.")

    fields = text.split()
    if (
        len(fields) not in {4, 5}
        or fields[0].split("@")[0] != "/project"
        or fields[1] != CONFIRM
        or not authority._token(fields[2], "[0-9a-f]{32}")
        or not authority._token(fields[3], "[0-9a-f]{16}")
    ):
        raise ValueError(f"Use /project {CONFIRM} <attempt> <confirmation>.")
    attempt, confirmation = fields[2:4]
    message = f"Planning repository attempt {attempt}. Use /project repository-status {attempt} to check progress."
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        preview = pending_preview(records, attempt)
        if (
            preview is None
            or any(
                preview["intent"][key] != value
                for key, value in (("owner", owner), ("bot", bot))
            )
            or update <= preview["intent"]["update"]
            or digest(preview)[:16] != confirmation
        ):
            raise ValueError(
                "No matching repository preview for this owner confirmation."
            )
        if ("destination" in preview) != (len(fields) == 5):
            raise ValueError("Choose the exact destination and mode from the preview.")
        if any(
            r["kind"] == "repository-cancel" and r["attempt"] == attempt
            for r in records
        ):
            raise ValueError("Project choice cancelled.")
        mode = fields[4] if len(fields) == 5 else None
        if mode:
            from emuru.projects.repository_destination import initialize, read_choice

            choice = read_choice(home, preview["repository"])
            if choice and choice["attempt"] == attempt and choice["mode"] != mode:
                raise ValueError(
                    f"Project choice already recorded as {choice['mode']}."
                )
        if any(
            r["kind"] in {KIND, PREPARED} and r["attempt"] == attempt for r in records
        ):
            return message
        if mode == "cancel":
            kind = "repository-cancel"
            supervisor._append(
                Path(home) / "emuru-projects/supervisor",
                records,
                size,
                {
                    "kind": kind,
                    "repository": preview["repository"],
                    "attempt": attempt,
                    "request": request,
                    "owner": owner,
                    "bot": bot,
                    "text_hash": hashlib.sha256(text.encode()).hexdigest(),
                    "response": authority._response(kind, len(records) + 1),
                },
                emergency=True,
            )
            return "Project choice cancelled."
        if authority.stopped(records, preview):
            raise ValueError("Project choice stopped.")
        if preview["scope"]["providers"] != [
            os.environ.get("EMURU_REPOSITORY_PROVIDER")
        ]:
            raise ValueError("Repository provider changed after the preview.")
        value = {
            key: field
            for key, field in preview.items()
            if key not in {"schema", "generation", "previous"}
        } | {
            "kind": KIND,
            "confirmation": {
                "request": request,
                "update": update,
                "preview": digest(preview),
            },
        }
        if "destination" in preview:
            require_admission(records)
            policy = authority._active(records, preview["repository"])
            if (
                not policy
                or policy["generation"] != preview["policy"]
                or policy["expires"] <= time.time()
            ):
                raise ValueError("Fresh destination policy unavailable.")
            path = authority._catalogue_path(
                home, policy["repository"], policy["binding"]
            )
            if str(path) != preview["destination"]:
                raise ValueError("Selected destination changed.")
            try:
                initialize(
                    home, path, policy["repository"], mode, request, attempt=attempt
                )
                value["baseline"] = read_choice(home, policy["repository"])["baseline"]
            except FileExistsError as error:
                raise ValueError(
                    "Project destination already exists. Choose a fresh destination."
                ) from error
        _admit(home, root, records, size, value)
    return message


def _admit(home, root, records, size, value):
    from emuru.projects.board import repository_card_baseline

    require_admission(records)
    validate_record(
        value | {"schema": 1, "generation": len(records) + 1, "previous": None},
        records,
        before_card=True,
    )
    policy = authority._active(records, value["repository"])
    if time.time() >= policy["expires"]:
        raise ValueError("Repository enrollment expired.")
    head = selected_head(home, policy)
    legacy = repository_card_baseline(home, value)
    value["baseline"] = legacy or value.get("baseline", head)
    if time.time() >= policy["expires"]:
        raise ValueError("Repository authority expired before admission.")
    prepared, size = supervisor._append(
        Path(home) / "emuru-projects/supervisor",
        records,
        size,
        value | {"kind": PREPARED},
    )
    try:
        complete_admission(home, root, records, size, prepared, head=head)
    except (ValueError, OSError, sqlite3.Error) as error:
        raise OSError("Repository card or intent persistence is uncertain.") from error


def submission(prepared):
    return {
        key: value
        for key, value in prepared.items()
        if key not in {"schema", "generation", "previous"}
    } | {"kind": KIND}


def complete_admission(home, root, records, size, prepared, *, head=None):
    from emuru.projects.board import repository_card, require_repository_card

    folder = Path(home) / "emuru-projects/supervisor"
    attempt = prepared["attempt"]
    policy = authority._active(records, prepared["repository"])
    reason = None
    if (
        not policy
        or prepared["policy"] != policy["generation"]
        or time.time() >= policy["expires"]
        or authority.stopped(records, prepared)
    ):
        reason = "authority"
    else:
        if head is None:
            head = selected_head(home, policy)
        if head != prepared["baseline"]:
            reason = "stale"
    if reason:
        supervisor._append(
            folder,
            records,
            size,
            {"kind": "repository-intent-refused", "attempt": attempt, "reason": reason},
            emergency=True,
        )
        return
    value = submission(prepared)
    value["task"] = repository_card(home, root, value)
    require_repository_card(home, value)
    supervisor._append(folder, records, size, value)


def recover_admission(home, root):
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if fenced(records):
            return
        settled = {
            r["attempt"]
            for r in records
            if r["kind"] in {KIND, "repository-intent-refused"}
        }
        for prepared in records:
            if prepared["kind"] == PREPARED and prepared["attempt"] not in settled:
                complete_admission(home, root, records, size, prepared)
                break


def materialize(home, provider):
    """Resolve an acknowledged plan's exact HEAD in the deployment trust domain."""
    from emuru.projects.board import require_repository_card

    with transaction(home) as (records, _):
        if fenced(records):
            return
        selected = next(
            (
                r
                for r in records
                if r["kind"] == KIND
                and not reservation(records, r["attempt"])
                and not any(
                    e["kind"] == "repository-intent-refused"
                    and e["attempt"] == r["attempt"]
                    for e in records
                )
            ),
            None,
        )
        if selected is None:
            return
        policy = authority._active(records, selected["repository"])
    try:
        if (
            not policy
            or selected["policy"] != policy["generation"]
            or time.time() >= policy["expires"]
            or selected["scope"]["providers"] != [provider]
        ):
            raise ValueError(
                "Repository policy expired, revoked or provider unavailable."
            )
        with transaction(home) as (records, _):
            require_admission(records)
            if authority._active(
                records, selected["repository"]
            ) != policy or authority.stopped(records, selected):
                raise ValueError("Repository intent cancelled or revoked.")
            require_repository_card(home, selected)
            contracts = authority.bound_checks(home, policy)
            if any(
                contracts[name]["path"] not in selected["scope"]["read"]
                for name in selected["scope"]["checks"]
            ):
                raise ValueError("Repository check exceeds the approved snapshot.")
            head = selected_head(home, policy)
            if selected.get("baseline", head) != head:
                raise BaselineChanged(
                    "Selected repository HEAD changed before reservation."
                )
        limits = policy["per_task"] | {
            "runs": 1,
        }
        authority.reserve(
            home,
            repository=selected["repository"],
            policy=selected["policy"],
            attempt=selected["attempt"],
            head=head,
            scope=selected["scope"],
            limits=limits,
            expires=min(int(time.time()) + limits["seconds"], policy["expires"]),
            intent=selected["intent"],
        )
    except BaselineChanged:
        refuse_stale(home, selected["attempt"])
    except (ValueError, OSError, SubprocessError):
        with supervisor._locked(home, write=True) as (parent, size, marker):
            records, size = supervisor._records(parent, size, marker)
            if not reservation(records, selected["attempt"]) and not any(
                r["kind"] == "repository-intent-refused"
                and r["attempt"] == selected["attempt"]
                for r in records
            ):
                supervisor._append(
                    Path(home) / "emuru-projects/supervisor",
                    records,
                    size,
                    {
                        "kind": "repository-intent-refused",
                        "attempt": selected["attempt"],
                    },
                )


def refuse_stale(home, attempt):
    from emuru.projects.repository_lifecycle import history

    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if history(records, attempt) or any(
            r["kind"] == "repository-intent-refused" and r["attempt"] == attempt
            for r in records
        ):
            return
        supervisor._append(
            Path(home) / "emuru-projects/supervisor",
            records,
            size,
            {
                "kind": "repository-intent-refused",
                "attempt": attempt,
                "reason": "stale",
            },
            emergency=True,
        )


def validate_refusal(value, records):
    from emuru.projects.repository_lifecycle import history

    if (
        set(value)
        != {"kind", "schema", "generation", "previous", "attempt"}
        | (value.keys() & {"reason"})
        or value.get("reason", "authority") not in {"authority", "stale"}
        or not any(
            r["kind"] in {KIND, PREPARED} and r["attempt"] == value["attempt"]
            for r in records
        )
        or any(
            r["kind"] == value["kind"] and r["attempt"] == value["attempt"]
            for r in records
        )
        or history(records, value["attempt"])
        or (
            value.get("reason") != "stale"
            and reservation(records, value["attempt"]) is not None
        )
    ):
        raise ValueError("Invalid repository intent refusal.")


def orphan_binding(home, records, reference, owner=None, bot=None):
    from emuru.projects.board import orphan_repository_cards

    try:
        with mutations._read_database(
            Path(home) / "emuru-mutations/mutations.sqlite"
        ) as db:
            if len(reference) != 32:
                requests = db.execute(
                    "SELECT request_id FROM request_updates "
                    "WHERE owner=? AND bot=? AND update_id=? LIMIT 2",
                    (str(owner), str(bot), reference),
                ).fetchall()
                if len(requests) != 1:
                    return None
                reference = hashlib.sha256(
                    ("repository:" + requests[0][0]).encode()
                ).hexdigest()[:32]
            candidates = orphan_repository_cards(home, reference)
            if len(candidates) != 1:
                return None
            task, tenant, raw, block = candidates[0]
            card = json.loads(raw, object_pairs_hook=unique_fields)
            if type(card) is not dict or card.get("schema") != 1:
                return None
            policy = next(
                (
                    r
                    for r in records
                    if r["kind"] == "repository-policy"
                    and r["generation"] == card.get("policy")
                    and r["repository"] == card.get("repository")
                    and (owner is None or (r["owner"], r["bot"]) == (owner, bot))
                ),
                None,
            )
            if (
                policy is None
                or tenant
                != digest(
                    ["repository", policy["owner"], policy["bot"], policy["repository"]]
                )
                or card.get("attempt") != reference
                or not authority._token(card.get("request"), "[0-9a-f]{32}")
                or hashlib.sha256(
                    ("repository:" + card["request"]).encode()
                ).hexdigest()[:32]
                != reference
                or not authority._token(
                    card.get("baseline"), "(?:[0-9a-f]{40}|[0-9a-f]{64})"
                )
            ):
                return None
            request = db.execute(
                "SELECT u.update_id,r.text_hash FROM request_updates u JOIN owner_requests r "
                "ON r.id=u.request_id AND r.owner=u.owner AND r.bot=u.bot AND r.vault=u.vault "
                "WHERE u.owner=? AND u.bot=? AND u.request_id=? ORDER BY u.rowid LIMIT 1",
                (str(policy["owner"]), str(policy["bot"]), card["request"]),
            ).fetchone()
    except FileNotFoundError:
        return None
    if request is not None:
        return task, card, block, policy, int(request[0]), request[1]
    return None


def orphan_status(home, records, reference, owner, bot):
    orphan = orphan_binding(home, records, reference, owner, bot)
    if orphan is None:
        return None
    _, card, block, policy, update, _ = orphan
    stale = block == "needs_input"
    if not stale and authority._active(records, policy["repository"]) is policy:
        try:
            stale = (
                time.time() < policy["expires"]
                and selected_head(home, policy) != card["baseline"]
            )
        except (ValueError, OSError):
            pass
    return {
        "attempt": card["attempt"],
        "request": update,
        "outcome": "interrupted",
        "reason": (
            "Original repository baseline is stale. Submit a fresh request for the current HEAD."
            if stale
            else "Interrupted repository card is blocked pending its original authenticated intent."
        ),
    }


def recover_legacy(home, root, provider):
    from emuru.projects import board
    from emuru.projects.repository_admission import PREPARE, PROVENANCE

    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if fenced(records) or not any(
            r["kind"] == "repository-policy" for r in records
        ):
            return
        bound = {
            r["attempt"] for r in records if r["kind"] in {KIND, PREPARED, PREVIEW}
        }
        for (key,) in board.unreconciled_repository_cards(home):
            attempt = key.removeprefix("emuru:repository:")
            if attempt in bound or not authority._token(attempt, "[0-9a-f]{32}"):
                continue
            orphan = orphan_binding(home, records, attempt)
            if orphan is None:
                continue
            task, card, block, policy, update, text_hash = orphan
            # Legacy cards lack an admission sequence relative to an owner stop.
            if (
                block is not None
                or authority.stopped(records, {"attempt": attempt})
                or any(
                    r["kind"] == "repository-stop"
                    and r["generation"] > policy["generation"]
                    and (r["owner"], r["bot"]) == (policy["owner"], policy["bot"])
                    for r in records
                )
            ):
                continue
            repo = policy["repository"]
            if (
                authority._active(records, repo) is not policy
                or time.time() >= policy["expires"]
            ):
                continue
            if selected_head(home, policy) != card["baseline"]:
                board.mark_stale_repository_card(
                    home, root, task, encoded(card).decode()
                )
                continue
            proof = legacy_transcript(
                home, card, policy, update, text_hash, PREPARE, PROVENANCE
            )
            if proof is None:
                continue
            intent, native_session, scope, context = proof
            if scope["providers"] != [provider]:
                continue
            value = {
                "kind": KIND,
                "task": task,
                "attempt": attempt,
                "intent": intent,
                "repository": repo,
                "policy": policy["generation"],
                "scope": scope,
                "baseline": card["baseline"],
                "native_session": native_session,
                **({"context": context} if context is not None else {}),
            }
            board.require_repository_card(home, value)
            supervisor._append(
                Path(home) / "emuru-projects/supervisor", records, size, value
            )
            return True
    return False


def legacy_transcript(home, card, policy, update, text_hash, prepare_tool, provenance):
    """Recover only the exact plan whose digests the trusted legacy card already committed."""
    owner, bot = policy["owner"], policy["bot"]
    try:
        with mutations._read_database(
            Path(home) / "emuru-telegram/queue.sqlite3"
        ) as db:
            receipt = db.execute(
                "SELECT session_key FROM updates JOIN repository_origins USING (sequence) "
                "WHERE bot_id=? AND update_id=? AND user_id=? AND chat_id=? AND confirmed=1",
                (bot, update, owner, owner),
            ).fetchone()
        if not receipt or not receipt[0]:
            return None
        route = receipt[0]
        with mutations._read_database(Path(home) / "state.db") as db:
            anchors = db.execute(
                "SELECT m.id,m.session_id,m.content FROM messages m JOIN sessions s ON s.id=m.session_id "
                "WHERE m.role='user' AND m.active=1 AND s.session_key=? "
                "AND json_extract(m.display_metadata, ?) = ? ORDER BY m.id LIMIT 8",
                (route, f"$.{provenance}.update", update),
            ).fetchall()
            anchors = [
                (row, sid, goal)
                for row, sid, goal in anchors
                if isinstance(goal, str)
                and hashlib.sha256(goal.encode()).hexdigest() == text_hash
            ]
            if len(anchors) != 1:
                return None
            row, session, goal = anchors[0]
            plan = db.execute(
                "SELECT role,tool_calls FROM messages WHERE session_id=? AND active=1 "
                "AND id>? ORDER BY id LIMIT 64",
                (session, row),
            )
            scopes = []
            for role, calls in plan:
                if role == "user":
                    break
                if role != "assistant" or not calls:
                    continue
                for call in json.loads(calls, object_pairs_hook=unique_fields):
                    function = call.get("function", {})
                    if function.get("name") != prepare_tool:
                        continue
                    scope = json.loads(
                        function["arguments"], object_pairs_hook=unique_fields
                    )
                    if authority._scope(scope) and digest(scope) == card["scope"]:
                        scopes.append(scope)
            if len(scopes) != 1:
                return None
            context = None
            if "context" in card:
                for (content,) in db.execute(
                    "SELECT content FROM messages WHERE session_id=? AND role='user' AND active=1 "
                    "AND id<? AND json_extract(display_metadata, ?) IS NOT NULL ORDER BY id DESC LIMIT 128",
                    (session, row, f"$.{provenance}.update"),
                ):
                    if isinstance(content, str) and digest(content) == card["context"]:
                        context = content
                        break
                if context is None:
                    return None
    except (FileNotFoundError, sqlite3.Error, ValueError, KeyError, TypeError):
        return None
    return (
        {
            "owner": owner,
            "bot": bot,
            "update": update,
            "request": card["request"],
            "goal": goal,
            "session": route,
        },
        session,
        scopes[0],
        context,
    )


def status(home, attempt, owner, bot):
    from emuru.projects.repository_lifecycle import NATIVE_ENGINE, Journal, history

    if not authority._token(attempt, "(?:[0-9a-f]{32}|[0-9]{1,19})"):
        raise ValueError("Use /project repository-status <attempt or request number>.")
    with transaction(home) as (records, _):
        matches = [
            record
            for record in records
            if record["kind"] in {KIND, PREVIEW, PREPARED}
            and (record["intent"]["owner"], record["intent"]["bot"]) == (owner, bot)
            and attempt in (record["attempt"], str(record["intent"]["update"]))
        ]
        if not matches:
            orphan = orphan_status(home, records, attempt, owner, bot)
            if orphan is not None:
                return orphan
            raise ValueError("No bound repository attempt.")
        intent = matches[-1]
        attempt = intent["attempt"]
        if intent["kind"] == PREVIEW:
            if authority.stopped(records, intent):
                return {"attempt": attempt, "outcome": "cancelled"}
            policy = authority._active(records, intent["repository"])
            if (
                not policy
                or policy["generation"] != intent["policy"]
                or time.time() >= policy["expires"]
            ):
                return {"attempt": attempt, "outcome": "preview_expired"}
            return {
                "attempt": attempt,
                "outcome": "awaiting_confirmation",
                "request": intent["intent"]["update"],
                "preview": confirmation_message(intent),
            }
        events = history(records, attempt)
        if events and events[-1]["phase"] == "finished":
            final = events[-1]
            evidence = Journal(home, events[0]["engine"]).read_evidence(
                attempt, final["evidence"]
            )
            if final["outcome"] != "completed":
                evidence.pop("patch", None)
            evidence.pop("native_evidence_sha256", None)
            if final["outcome"] == "completed" and events[0]["engine"] == NATIVE_ENGINE:
                evidence["native_evidence_sha256"] = final["evidence"]
            return evidence | {
                "attempt": attempt,
                "outcome": final["outcome"],
                "request": intent["intent"]["update"],
            }
        refusal = next(
            (
                r
                for r in records
                if r["kind"] == "repository-intent-refused" and r["attempt"] == attempt
            ),
            None,
        )
        if refusal:
            return {
                "attempt": attempt,
                "outcome": "failed",
                "request": intent["intent"]["update"],
                "reason": (
                    "Original repository baseline is stale. Submit a fresh request for the current HEAD."
                    if refusal.get("reason") == "stale"
                    else "repository authority, budget or baseline unavailable"
                ),
            }
        grant = reservation(records, attempt)
        restricted = authority.stopped(records, intent)
        if grant:
            try:
                authority.require_reservation(records, attempt, digest(grant))
            except ValueError:
                restricted = True
        executing = bool(events)
        if executing and not restricted and events[0]["engine"] == NATIVE_ENGINE:
            from emuru.projects.board import require_repository_card

            try:
                require_repository_card(home, intent, claimed=True)
            except (ValueError, OSError):
                executing = False
        return {
            "attempt": attempt,
            "request": intent["intent"]["update"],
            "outcome": (
                "stopping; awaiting teardown proof"
                if restricted and events
                else "interrupted"
                if restricted
                else "executing"
                if executing
                else "awaiting claim verification"
                if events
                else "planning"
            ),
        }


def claim_notice(home, owner, bot):
    """Durably claim one terminal notice before any Telegram egress."""
    from emuru.projects.repository_lifecycle import KIND as STAGE

    with transaction(home) as (records, _):
        terminal = {
            r["attempt"]
            for r in records
            if r["kind"] == "repository-intent-refused"
            or (r["kind"] == STAGE and r["phase"] == "finished")
        }
        intents = {
            r["attempt"]: r["intent"]["update"]
            for r in records
            if r["kind"] in {KIND, PREPARED}
            and r["attempt"] in terminal
            and (r["intent"]["owner"], r["intent"]["bot"]) == (owner, bot)
        }
    if not intents:
        return None
    folder = delivery_folder(home)
    for attempt, update in intents.items():
        if notice_state(home, attempt) != "pending":
            continue
        report = status(home, attempt, owner, bot)
        if start_notice(folder, attempt, owner, bot, update):
            return update, report, folder, attempt
    return None


def delivery_folder(home):
    folder = Path(home) / "emuru-telegram/repository-deliveries"
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    with mutations.directory(folder.parent) as parent:
        mutations.private_directory(parent)
        try:
            os.mkdir(folder.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with mutations.directory(folder) as fd:
        mutations.private_directory(fd)
    return folder


def notice_state(home, attempt):
    folder = Path(home) / "emuru-telegram/repository-deliveries"
    if (folder / f"{attempt}.delivered").exists():
        return "delivered"
    if (folder / f"{attempt}.claimed").exists():
        return "uncertain"
    return "pending"


def start_notice(folder, attempt, owner, bot, update):
    from emuru.projects.coder_board import _write_new
    from emuru.projects.scout import encoded

    try:
        _write_new(
            folder,
            f"{attempt}.claimed",
            encoded({"owner": owner, "bot": bot, "update": update}),
        )
    except FileExistsError:
        return False
    return True


def finish_notice(folder, attempt):
    from emuru.models.gateway import write_private

    write_private(folder / f"{attempt}.delivered", "delivered")
    with mutations.directory(folder) as fd:
        os.fsync(fd)
