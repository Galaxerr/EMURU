"""Durable owner decisions for repository previews."""

import asyncio
import json
import os
import re
from uuid import uuid4

from emuru.projects import github_app, publication_owner, publication_service
from emuru.projects.repository_publication import ZERO, requested_branch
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


def prepare(queue, bot, update, kind, payload, *, source=None):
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
                int(queue.now()) + TTL,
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
    return row


async def present(execution, row, text):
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
        return
    message = await execution._app.bot.send_message(
        chat_id=queue.owner_id,
        text=text,
        reply_markup={
            "inline_keyboard": [
                [
                    {"text": label, "callback_data": f"emuru:repo:{action}:{row['id']}"}
                    for label, action in (("Accept", "a"), ("Decline", "r"))
                ]
            ]
        },
    )
    if type(message.message_id) is not int or message.message_id <= 0:
        raise ValueError("Repository prompt delivery could not be verified.")
    with queue.transaction():
        queue.db.execute(
            "UPDATE repository_prompts SET delivery=? WHERE id=?",
            (message.message_id, row["id"]),
        )


async def preview_creation(execution, bot, update, target):
    row = prepare(execution.queue, bot, update, "create", target)
    visibility = "private" if target["private"] else "public"
    await present(
        execution,
        row,
        f"Create {github_app.OWNER}/{target['name']} on GitHub?\n"
        f"Visibility: {visibility}. GitHub will initialize a README.\n"
        "Accept here, send /accept, or say “I approve” within five minutes.",
    )


async def preview_push(execution, bot, update, preview, *, source=None):
    if preview["status"] != "preview":
        await execution._app.bot.send_message(
            chat_id=execution.queue.owner_id, text=publication_owner.render(preview)
        )
        return
    identifier, attempt = preview["id"], preview["attempt"]
    row = prepare(
        execution.queue,
        bot,
        update,
        "push",
        {"identifier": identifier, "attempt": attempt},
        source=source,
    )
    expected = "new branch" if preview["expected"] == ZERO else preview["expected"]
    files = ", ".join(preview.get("files", ()))
    if len(files) > 1100:
        files = files[:1100] + "…"
    await present(
        execution,
        row,
        f"Publish the reviewed change to {preview['repository']} (ID {preview['repository_id']})?\n"
        f"Working branch: {preview['branch']}\nExpected head: {expected}\n"
        f"Reviewed commit: {preview['commit']}\n"
        f"Changed files: {files}\n"
        "Verify privileged CI is disabled before accepting. "
        "Accept here, send /accept, or say “I approve” within five minutes.",
    )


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
            return f"Created {repository} (repository ID {result['repository_id']}). GitHub App access verified."
        case "selection_required":
            return (
                f"Created {repository} (repository ID {result['repository_id']}). "
                "Select it in the GitHub App installation, then check /project repository-created "
                f"{repository.split('/')[-1]} before editing."
            )
        case "rejected":
            return f"GitHub refused to create {repository}. An existing repository cannot be adopted."
        case "uncertain":
            return f"Creation of {repository} is unconfirmed. Check /project repository-created {repository.split('/')[-1]}."
        case _:
            return "No repository creation receipt."


def decision(text):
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


def consume(queue, row, action, update):
    with queue.transaction():
        return (
            queue.db.execute(
                """
            UPDATE OR IGNORE repository_prompts SET decision=?, decision_update=?
            WHERE id=? AND decision IS NULL AND expires>?
            """,
                (action, update, row["id"], queue.now()),
            ).rowcount
            == 1
        )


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
            r"/project(?:@\w+)? repository-created ([a-zA-Z0-9._-]{1,100})", text
        )
        if creation_enabled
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
        target or status or rows or changed_branch or command == "/accept" or reply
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
                result = creation_report(
                    await asyncio.to_thread(
                        publication_service.call,
                        {"kind": "creation-status", "name": status[1]},
                    )
                )
            except (OSError, ValueError) as error:
                result = (
                    str(error)
                    if isinstance(error, ValueError)
                    else "Repository status unavailable."
                )
        elif not rows:
            result = "No applicable repository approval. Request a fresh preview."
        else:
            notes = (
                mutations.pending_previews(*execution.mutation_target, owner, bot)
                if not identifier
                and not reply
                and execution.mutation_target is not None
                else []
            )
            if len(rows) + len(notes) > 1:
                names = [note["path"] for note in notes]
                names.extend(
                    json.loads(row["payload"]).get("name", "reviewed code change")
                    for row in rows
                )
                await send(
                    chat_id=owner,
                    text="Which proposal do you mean? " + ", ".join(names) + ".",
                )
                return True
            row = rows[0]
            if not consume(queue, row, action, uid):
                result = "Repository approval expired or was already used."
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
                        result = publication_owner.render(
                            await asyncio.to_thread(
                                publication_owner.approve_push,
                                execution.mutation_target[0],
                                approved["identifier"],
                                owner,
                                bot,
                                f"telegram-approval:{bot}:{uid}",
                                still_confirmed,
                            )
                        )
                    else:
                        result = creation_report(
                            await asyncio.to_thread(
                                publication_service.call,
                                {"kind": "create", "identifier": row["id"]} | approved,
                                guard=still_confirmed,
                            )
                        )
                except (OSError, ValueError) as error:
                    result = (
                        str(error)
                        if isinstance(error, ValueError)
                        else "Repository response unavailable. Check the action status before proceeding."
                    )
        await send(chat_id=owner, text=result)
    return True
