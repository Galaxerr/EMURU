"""Durable owner decisions for repository previews."""

import asyncio
import hashlib
import json
import os
import re
import time
from uuid import uuid4

from emuru.projects import (
    github_app,
    publication_owner,
    publication_service,
    repository_setup,
)
from emuru.projects.repository_publication import (
    requested_branch,
    requested_branches,
    working_branch,
)
from emuru.telegram.queue import approval_reply, confirmed_repository_claim
from emuru.vault import mutations

TTL = 300
CREATE = re.compile(
    r"(?:please\s+)?(?:(?:can|could|would) you\s+)?"
    r"(?:create|make|initialize)\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?"
    r"(?:(?P<visibility>private|public)\s+)?(?:github\s+)?(?:repository|repo)\s+"
    r"(?:(?:called|named)\s+)?(?P<name>[a-z0-9._-]{1,100}?)[.!?]?",
    re.IGNORECASE,
)
PROJECT_NOTE = re.compile(
    r"(?:please\s+)?(?:(?:can|could|would) you\s+)?"
    r"(?:create|save|write|make)\s+(?:a\s+)?(?:new\s+)?"
    r"project note\s+(?:for|called|named|titled)\s+([^\r\n]{1,100})",
    re.IGNORECASE,
)
NOTE_REQUEST = re.compile(
    r"(?:please\s+)?(?:(?:can|could|would) you\s+)?"
    r"(?P<action>create|save|write|make|edit|update|change)\s+"
    r"(?:(?:a|the|my)\s+)?(?:new\s+)?(?:project\s+)?note"
    r"(?:\s+(?:(?:for|called|named|titled)\s+)?(?P<target>[^\r\n]{1,120}?))?[.!?]?",
    re.IGNORECASE,
)


def note_request(text):
    match = NOTE_REQUEST.fullmatch(text.strip())
    if match is None:
        return None
    target = match["target"]
    if not target:
        return "Which note should I work on?", False
    action = (
        "edit"
        if match["action"].casefold() in {"edit", "update", "change"}
        else "create"
    )
    return f"On it, boss! I’ll {action} the note {target}.", True


def project_note_name(text):
    match = PROJECT_NOTE.fullmatch(text.strip())
    return re.sub(r"[^a-z0-9]+", "-", match[1].casefold()).strip("-") if match else ""


def creation_request(text):
    match = CREATE.fullmatch(text.strip())
    if match is None or match["name"] in {".", ".."}:
        return None
    return {
        "name": github_app.repository_name(match["name"]),
        "private": (match["visibility"] or "").casefold() != "public",
    }


def prepare(queue, bot, update, kind, payload, *, source=None, ttl=TTL):
    owner = queue.owner_id
    source = source if source is not None else f"{kind}:{update}"
    with queue.transaction():
        inserted = queue.db.execute(
            """
            INSERT OR IGNORE INTO repository_prompts
                (id, owner, bot, source, source_update, kind, payload, expires)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                owner,
                bot,
                source,
                update,
                kind,
                json.dumps(payload),
                int(queue.now()) + ttl,
            ),
        ).rowcount
        row = queue.db.execute(
            "SELECT * FROM repository_prompts WHERE owner=? AND bot=? AND source=?",
            (owner, bot, source),
        ).fetchone()
        if inserted and kind in {"create", "push"}:
            queue.db.execute(
                """
                UPDATE repository_prompts SET decision='superseded'
                WHERE owner=:owner AND bot=:bot AND kind=:kind AND decision IS NULL
                AND (kind='create' OR json_extract(payload, '$.attempt')=:attempt)
                AND id!=(
                    SELECT id FROM repository_prompts
                    WHERE owner=:owner AND bot=:bot AND kind=:kind
                    AND (kind='create' OR json_extract(payload, '$.attempt')=:attempt)
                    ORDER BY source_update DESC, rowid DESC LIMIT 1
                )
                """,
                {
                    "owner": owner,
                    "bot": bot,
                    "kind": kind,
                    "attempt": payload.get("attempt"),
                },
            )
        if inserted and kind == "note":
            queue.db.execute(
                """UPDATE repository_prompts SET decision='superseded'
                WHERE owner=? AND bot=? AND kind='note'
                AND (decision IS NULL OR decision='revision_requested') AND id!=?
                AND json_extract(payload, '$.proposal')=?""",
                (owner, bot, row["id"], payload["proposal"]),
            )
    return row


async def present(execution, row, text, *, patch=None):
    queue = execution.queue
    with queue.transaction():
        started = queue.db.execute(
            """
            UPDATE repository_prompts SET sent_at=?
            WHERE id=? AND sent_at IS NULL AND decision IS NULL AND expires>?
            """,
            (int(queue.now()), row["id"], queue.now()),
        )
    if started.rowcount != 1:
        return row["delivery"]
    markup = {
        "inline_keyboard": [
            [
                {"text": label, "callback_data": f"emuru:repo:{action}:{row['id']}"}
                for label, action in (("Accept", "a"), ("Decline", "r"))
                if action != "a" or not json.loads(row["payload"]).get("voice")
            ]
        ]
    }
    bot = execution._app.bot
    if patch is None:
        message = await bot.send_message(
            chat_id=queue.owner_id, text=text, reply_markup=markup
        )
    else:
        from emuru.telegram.patch_preview import send_patch

        message = await send_patch(bot, queue.owner_id, text, patch, markup)
    if type(message.message_id) is not int or message.message_id <= 0:
        raise ValueError("Repository prompt delivery could not be verified.")
    with queue.transaction():
        queue.db.execute(
            "UPDATE repository_prompts SET delivery=? WHERE id=?",
            (message.message_id, row["id"]),
        )
    return message.message_id


async def preview_creation(execution, bot, update, target):
    if execution.mutation_target is not None:
        setup = repository_setup.preset(execution.mutation_target[0])
        if setup is not None:
            repository_setup.local_name(target["name"])
            target = target | {"setup": setup}
    row = prepare(execution.queue, bot, update, "create", target)
    target = json.loads(row["payload"])
    visibility = "private" if target["private"] else "public"
    setup_text = ""
    if setup := target.get("setup"):
        scope, task = setup["scope"], setup["per_task"]
        setup_text = (
            f"Working branch {setup['branch']}. Accepting also sets up reviewed edits.\n"
            f"Files I may read: {', '.join(scope['read'])}. "
            f"Files I may edit: {', '.join(scope['write']) or 'none'}. "
            f"Files I may create: {', '.join(scope['create']) or 'none'}.\n"
            f"The grant expires {setup['seconds']} seconds after approval. "
            f"Each run gets {task['seconds']} seconds, {task['model_iterations']} model iterations "
            f"and {task['checks']} checks, with {setup['total']['runs']} runs total. "
            "Each later diff needs separate approval.\n"
        )
    await present(
        execution,
        row,
        f"Create {github_app.OWNER}/{target['name']} on GitHub?\n"
        f"Visibility: {visibility}. GitHub will initialize a README.\n"
        + setup_text
        + "Accept here, send /accept, or say “I approve” within five minutes.",
    )


async def preview_push(execution, bot, update, preview, *, source=None):
    if preview["status"] != "preview":
        await execution._app.bot.send_message(
            chat_id=execution.queue.owner_id,
            text=publication_result(execution.queue, bot, preview),
        )
        return
    identifier, attempt = preview["id"], preview["attempt"]
    row = prepare(
        execution.queue,
        bot,
        update,
        "push",
        {
            "identifier": identifier,
            "attempt": attempt,
            "name": f"{preview['repository']} on {preview['branch']}",
            "branch": preview["branch"],
        },
        source=source,
    )
    await present(
        execution,
        row,
        f"Publish these changes to {preview['repository']} on {preview['branch']}?\n"
        "Verify privileged CI is disabled before accepting.",
        patch=preview["patch"],
    )


def publication_result(queue, bot, result):
    confirmation = False
    if result["status"] == "published" and result.get("receipt"):
        confirmation = (
            queue.db.execute(
                "INSERT OR IGNORE INTO publication_confirmations VALUES (?,?,?)",
                (result["id"], queue.owner_id, bot),
            ).rowcount
            == 1
        )
    return publication_owner.render(result, confirmation=confirmation)


async def offer_saved_project(execution, home, vault, owner, bot, update):
    if os.environ.get("EMURU_REPOSITORY_CREATION") != "1":
        return
    saved = mutations.saved_project_note(home, vault, owner, bot, update)
    if saved is not None:
        request, name = saved
        row = prepare(
            execution.queue,
            bot,
            update,
            "note-offer",
            {"name": name, "private": True},
            source=f"note-offer:{request}",
        )
        await present(
            execution,
            row,
            "Project note saved. Would you like to prepare a GitHub repository preview? "
            "Accept here, send /accept, or say “I approve” within five minutes.",
        )


def creation_report(result):
    repository = result.get("repository")
    match result["status"]:
        case "created":
            return f"I created {repository} on GitHub, boss."
        case "selection_required":
            return (
                f"I created {repository}, boss, but I couldn’t finish setting it up for edits. "
                f"Say ‘finish setting up {repository.split('/')[-1]}’ to try again."
            )
        case "rejected":
            return f"GitHub declined the request to create {repository}."
        case "uncertain":
            return f"I couldn’t confirm that GitHub created {repository}."
        case _:
            return "I couldn’t find a confirmed creation request for that repository."


async def retry_creation_access(result):
    if result["status"] != "selection_required":
        return result
    name = result["repository"].split("/")[-1]
    for delay in (1, 2):
        await asyncio.sleep(delay)
        try:
            async with asyncio.timeout(5):
                current = await asyncio.to_thread(
                    publication_service.call, {"kind": "creation-status", "name": name}
                )
        except (OSError, ValueError):
            continue
        if (
            current.get("repository_id") == result["repository_id"]
            and current.get("approval") == result.get("approval")
            and current["status"] == "created"
        ):
            return current
    return result


def setup_record(queue, bot, name):
    return queue.db.execute(
        """SELECT * FROM repository_prompts
        WHERE owner=? AND bot=? AND kind='create' AND decision='a'
        AND json_extract(payload,'$.name')=? COLLATE NOCASE
        AND json_type(payload,'$.setup')='object'
        ORDER BY source_update LIMIT 1""",
        (queue.owner_id, bot, name),
    ).fetchone()


async def finish_setup(execution, row, report):
    async with execution._repository_setup:
        return await complete_setup(execution, row, report)


async def complete_setup(execution, row, report):
    if (
        row is None
        or execution.mutation_target is None
        or "repository_id" not in report
    ):
        return creation_report(await retry_creation_access(report))
    if report.get("approval") != row["id"]:
        raise ValueError("This setup approval does not match the confirmed creation.")
    queue = execution.queue
    with queue.transaction():
        payload = json.loads(
            queue.db.execute(
                "SELECT payload FROM repository_prompts WHERE id=?", (row["id"],)
            ).fetchone()[0]
        )
        if (
            payload.get("repository_id", report["repository_id"])
            != report["repository_id"]
        ):
            raise ValueError("The recorded GitHub repository identity changed.")
        payload["repository_id"] = report["repository_id"]
        queue.db.execute(
            "UPDATE repository_prompts SET payload=? WHERE id=?",
            (json.dumps(payload), row["id"]),
        )
    report = await retry_creation_access(report)
    try:
        await asyncio.to_thread(
            repository_setup.complete,
            execution.mutation_target[0],
            report,
            payload,
            row["id"],
            queue.owner_id,
            row["bot"],
        )
    except (OSError, ValueError):
        return creation_report(report | {"status": "selection_required"})
    return f"{report['repository']} is ready for reviewed edits on {payload['setup']['branch']}, boss."


async def resume_setup(execution, bot, name):
    row = setup_record(execution.queue, bot, name)
    if row is not None and json.loads(row["payload"]).get("setup_revoked"):
        return "Edit authority was revoked. The previous setup is closed."
    report = await asyncio.to_thread(
        publication_service.call, {"kind": "creation-status", "name": name}
    )
    return await finish_setup(execution, row, report)


def revoke_setup(execution, row, text, request):
    from emuru.projects.coder import coder_authority as authority
    from emuru.projects.supervisor_lifecycle import snapshot

    queue = execution.queue
    home, _ = execution.mutation_target
    data = json.loads(row["payload"])
    repository = repository_setup.local_name(data["name"])
    policy = authority._active(snapshot(home), repository)
    if policy is not None:
        if policy.get("setup", policy["request"]) != row["id"]:
            raise ValueError("This setup belongs to a different enrollment.")
        authority._commit(
            home,
            {
                "kind": "repository-revoke",
                "repository": repository,
                "policy": policy["generation"],
                "owner": queue.owner_id,
                "bot": row["bot"],
                "request": request,
                "text_hash": hashlib.sha256(text.encode()).hexdigest(),
            },
        )
    queue.db.execute(
        "UPDATE repository_prompts SET payload=json_set(payload,'$.setup_revoked',1) WHERE id=?",
        (row["id"],),
    )
    return f"I revoked edit authority for {data['name']}."


def decision(text):
    if qualified_response(text):
        return "revision_requested", None
    parts = text.split()
    command = parts[0].split("@")[0]
    if command == "/accept":
        if len(parts) == 1:
            return "a", None
        if (
            len(parts) == 3
            and parts[1] in {"a", "r"}
            and re.fullmatch(r"[0-9a-f]{32}", parts[2])
        ):
            return parts[1], parts[2]
        return None, None
    if command == "/reject" and len(parts) == 1:
        return "r", None
    response = mutations_response(text)
    return response, None


def qualified_response(text):
    return (
        re.match(
            r"(?i)^(?:yes|ok(?:ay)?|(?:i )?(?:accept|approve))(?:[, ]+)"
            r"(?:but|(?:only )?if|provided(?: that)?)\b",
            text.strip(),
        )
        is not None
    )


def mutations_response(text):
    from emuru.telegram.queue import proposal_response

    normalized = text.strip().casefold().rstrip(".!")
    if normalized in {"go ahead", "yes, please", "no, thanks"}:
        return "r" if normalized == "no, thanks" else "a"
    response = proposal_response("", "", text)
    if response.startswith("/apply"):
        return "a"
    if response.startswith("/cancel"):
        return "r"
    return None


def applicable(queue, bot, update, message, identifier, *, reply_to=None):
    rows = queue.db.execute(
        """
        SELECT * FROM repository_prompts WHERE owner=? AND bot=? AND decision IS NULL
        AND expires>? AND delivery IS NOT NULL AND source_update<? AND sent_at<=?
        """,
        (queue.owner_id, bot, queue.now(), update, message["date"]),
    )
    return [
        row
        for row in rows
        if (
            row["delivery"] == reply_to
            if reply_to is not None
            else row["id"] == identifier and row["delivery"] == message["message_id"]
            if identifier
            else row["delivery"] < message["message_id"]
        )
    ]


def consume(queue, row, action, update, *, condition=None):
    payload = json.loads(row["payload"])
    if condition is not None:
        payload["condition"] = condition
    if action == "a" and row["kind"] == "create" and (setup := payload.get("setup")):
        payload["setup_expires"] = int(time.time()) + setup["seconds"]
    with queue.transaction():
        return (
            queue.db.execute(
                """
                UPDATE OR IGNORE repository_prompts SET decision=?, decision_update=?, payload=?
            WHERE id=? AND decision IS NULL AND expires>?
            """,
                (action, update, json.dumps(payload), row["id"], queue.now()),
            ).rowcount
            == 1
        )


async def revise_push(execution, row, condition, bot, uid, deadline):
    from emuru.projects.coder import coder_intent

    if execution.mutation_target is None:
        return "Repository work requires an active vault."
    home, vault = execution.mutation_target
    owner = execution.queue.owner_id
    previous = json.loads(row["payload"])
    branches = requested_branches(condition)
    if len(branches) > 1:
        return "Which permitted working branch should I use?"
    try:
        branch = working_branch(
            next(iter(branches), None) or previous.get("branch", "")
        )
        plan, policy, session, context = publication_owner.revision_plan(
            home, previous["attempt"], owner, bot
        )
        async with asyncio.timeout_at(deadline):
            await asyncio.to_thread(
                publication_owner.check_branch,
                home,
                plan["repository"],
                owner,
                bot,
                branch,
            )
    except (OSError, ValueError, StopIteration):
        return "I need a fresh repository request with a permitted branch."
    request, repeated = mutations.begin_request(
        home, vault, owner, bot, uid, condition, fresh=True
    )
    if repeated:
        return None
    mutations.activate_request(home, request, execution.queue.path, bot, uid)
    try:
        intent = coder_intent.intake(home, vault, condition, owner, bot, request, uid)
        message = await execution._app.bot.send_message(
            chat_id=owner,
            text=f"On it, boss! I’ll revise the change in {plan['repository']} on {branch}",
            parse_mode=None,
        )
        delivery = getattr(message, "message_id", None)
        coder_intent.admit(
            home,
            vault,
            execution.root,
            intent,
            plan,
            policy_generation=policy,
            native_session=session,
            deadline=deadline,
            context=context,
            branch=branch,
            delivery=delivery,
        )
        mutations.finish_request(home, request)
    except (OSError, ValueError):
        return "I couldn’t prepare the revision within the current repository grant."
    finally:
        with mutations.journal(home) as db:
            db.execute("DELETE FROM active_request WHERE request_id=?", (request,))
            db.commit()
    return None


async def handle(execution, payload, session_key):
    queue = execution.queue
    bot = execution.identity()[0]
    uid, message = payload["update_id"], payload["message"]
    text = message["text"]
    reply = queue.approval_reply(bot, uid)
    creation_enabled = os.environ.get("EMURU_REPOSITORY_CREATION") == "1"
    action, identifier = decision(text)
    command = text.split()[0].split("@")[0]
    target = creation_request(text) if creation_enabled else None
    status = (
        re.fullmatch(
            r"(?:/project(?:@\w+)? repository-created|finish setting up) ([a-zA-Z0-9._-]{1,100}?)[.!?]?",
            text,
            re.IGNORECASE,
        )
        if creation_enabled
        else None
    )
    revoke = (
        re.fullmatch(
            r"revoke (?:edit authority for|edits for) ([a-z0-9_-]+)[.!]?",
            text,
            re.IGNORECASE,
        )
        if creation_enabled and execution.mutation_target is not None
        else None
    )
    if reply and not text.startswith(("/apply ", "/cancel ", "/revise ")):
        action, identifier = decision(reply["response"])
        if action and identifier is None:
            rows = applicable(
                queue, bot, uid, message, None, reply_to=reply["delivery"]
            )
            target = status = None
        else:
            reply = None
    else:
        reply = None
    if reply is None:
        rows = applicable(queue, bot, uid, message, identifier) if action else []
    resumed = None
    if action == "revision_requested":
        resumed = queue.db.execute(
            """SELECT * FROM repository_prompts
            WHERE owner=? AND bot=? AND decision_update=? AND expires>?
            AND kind IN ('note','push') AND decision='revision_requested'
            AND json_type(payload,'$.handoff_started') IS NULL
            AND json_extract(payload,'$.condition')=?""",
            (
                queue.owner_id,
                bot,
                uid,
                queue.now(),
                reply["response"] if reply else text,
            ),
        ).fetchone()
        if resumed is not None:
            rows = [resumed]
    if any(row["kind"] == "note" for row in rows):
        notes = {}
        if execution.mutation_target is not None:
            notes = {
                note["proposal_id"]: note["approval_digest"]
                for note in mutations.pending_previews(
                    *execution.mutation_target, queue.owner_id, bot
                )
            }
        eligible = []
        for row in rows:
            data = json.loads(row["payload"])
            if row["kind"] != "note" or notes.get(data["proposal"]) == data["digest"]:
                eligible.append(row)
        rows = eligible
    changed_branch = (
        requested_branch(text)
        if execution.mutation_target is not None
        and os.environ.get("EMURU_PUBLICATION_REPOSITORY")
        and re.match(r"(?i)^(?:please\s+)?(?:publish|push)\s+", text)
        else None
    )
    if reply:
        changed_branch = None
    if not (
        target
        or status
        or revoke
        or rows
        or changed_branch
        or command == "/accept"
        or reply
        or action
        and not text.startswith("/")
    ):
        return False

    with execution._turn_scope(uid, session_key, notice=True) as turn:
        send = execution._app.bot.send_message
        owner = queue.owner_id
        if not (reply or queue.repository_receipt(bot, uid)):
            result = "Repository actions require an original message or button from the private owner chat."
        elif target:
            await preview_creation(execution, bot, uid, target)
            return True
        elif revoke:
            row = setup_record(queue, bot, revoke[1])
            if row is None:
                result = "Which managed repository should I revoke edits for?"
            else:
                home, vault = execution.mutation_target
                request, _ = mutations.begin_request(
                    home, vault, owner, bot, uid, text, fresh=True
                )
                try:
                    async with execution._repository_setup:
                        result = revoke_setup(execution, row, text, request)
                except (OSError, ValueError) as error:
                    result = str(error)
                finally:
                    mutations.finish_request(home, request)
        elif changed_branch:
            pending = [
                row
                for row in applicable(queue, bot, uid, message, None)
                if row["kind"] == "push"
            ]
            if len(pending) == 1:
                consume(queue, pending[0], "superseded", uid)
                attempt = json.loads(pending[0]["payload"])["attempt"]
                try:
                    preview = await asyncio.to_thread(
                        publication_owner.prepare_push,
                        execution.mutation_target[0],
                        attempt,
                        changed_branch,
                        owner,
                        bot,
                        f"telegram-push:{bot}:{uid}",
                    )
                except (OSError, ValueError) as error:
                    result = (
                        str(error)
                        if isinstance(error, ValueError)
                        else "Publication preview unavailable."
                    )
                else:
                    await preview_push(execution, bot, uid, preview)
                    return True
            else:
                result = "Specify the reviewed attempt with /project publish-push <attempt> <branch>."
        elif status:
            try:
                if command == "/project":
                    result = creation_report(
                        await asyncio.to_thread(
                            publication_service.call,
                            {"kind": "creation-status", "name": status[1]},
                        )
                    )
                else:
                    result = await resume_setup(execution, bot, status[1])
            except (OSError, ValueError) as error:
                result = (
                    str(error)
                    if isinstance(error, ValueError)
                    else "Repository status unavailable."
                )
        elif not rows:
            result = "No applicable repository approval. Request a fresh preview."
        else:
            if len(rows) > 1:
                names = [
                    json.loads(row["payload"]).get("name", "reviewed code change")
                    for row in rows
                ]
                await send(
                    chat_id=owner,
                    text="Which proposal do you mean? " + ", ".join(names) + ".",
                )
                return True
            row = rows[0]
            if (
                action == "a"
                and not reply
                and row["kind"] == "note"
                and mutations.voice_proposal(
                    execution.mutation_target[0], json.loads(row["payload"])["proposal"]
                )
            ):
                await send(
                    chat_id=owner,
                    text="Reply to the latest preview with typed approval.",
                )
                return True
            condition = (
                (reply["response"] if reply else text)
                if action == "revision_requested"
                else None
            )
            consumed = resumed is not None or consume(
                queue, row, action, uid, condition=condition
            )
            if consumed and condition is not None and row["kind"] in {"note", "push"}:
                consumed = (
                    queue.db.execute(
                        """UPDATE repository_prompts SET payload=json_set(payload,'$.handoff_started',1)
                    WHERE id=? AND decision='revision_requested' AND decision_update=?
                    AND json_type(payload,'$.handoff_started') IS NULL""",
                        (row["id"], uid),
                    ).rowcount
                    == 1
                )
            if not consumed:
                result = "Repository approval expired or was already used."
            elif row["kind"] == "note":
                note = json.loads(row["payload"])
                if condition is not None:
                    return f"/revise {note['proposal']} {condition}"
                revision = note["digest"][:16]
                if action == "a":
                    return f"/apply {note['proposal']} writers-paused {revision}"
                return f"/cancel {note['proposal']} {revision}"
            elif condition is not None:
                if row["kind"] == "push":
                    result = await revise_push(
                        execution, row, condition, bot, uid, turn.deadline
                    )
                    if result is None:
                        return True
                else:
                    result = "I’ve closed this revision. A fresh preview needs your approval."
            elif action == "r":
                result = "Repository action declined."
            elif row["kind"] != "push" and not creation_enabled:
                result = "GitHub repository creation is disabled."
            elif row["kind"] == "note-offer":
                await preview_creation(execution, bot, uid, json.loads(row["payload"]))
                return True
            else:

                def still_confirmed():
                    with mutations._read_database(queue.path) as db:
                        if (
                            not turn.open
                            or queue.now() >= row["expires"]
                            or not (
                                approval_reply(db, bot, uid, owner)
                                if reply
                                else confirmed_repository_claim(db, bot, uid, owner)
                            )
                        ):
                            raise ValueError("Repository approval is no longer active.")

                queue.mark_tools_started(bot, uid)
                try:
                    approved = json.loads(row["payload"])
                    if row["kind"] == "push":
                        if execution.mutation_target is None:
                            raise ValueError(
                                "Repository publication requires an active vault binding."
                            )
                        result = publication_result(
                            queue,
                            bot,
                            await asyncio.to_thread(
                                publication_owner.approve_push,
                                execution.mutation_target[0],
                                approved["identifier"],
                                owner,
                                bot,
                                f"telegram-approval:{bot}:{uid}",
                                still_confirmed,
                            ),
                        )
                    else:
                        result = await finish_setup(
                            execution,
                            setup_record(queue, bot, approved["name"]),
                            await asyncio.to_thread(
                                publication_service.call,
                                {
                                    "kind": "create",
                                    "identifier": row["id"],
                                    "name": approved["name"],
                                    "private": approved["private"],
                                },
                                guard=still_confirmed,
                            ),
                        )
                except (OSError, ValueError) as error:
                    result = (
                        str(error)
                        if isinstance(error, ValueError)
                        else "Repository response unavailable. Check the action status before proceeding."
                    )
        await send(chat_id=owner, text=result)
    return True
