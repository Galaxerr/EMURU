"""Durable Telegram queue, transport policy, and read-only redacted diagnostics."""

import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA_VERSION = 1
QUEUE_STATES = (
    "queued",
    "started",
    "completed",
    "failed",
    "interrupted",
    "expired",
    "rejected",
)
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
ERROR_CODES = frozenset(
    {
        "turn_timeout",
        "queue_database_error",
        "turn_failed",
        "provider_failed",
        "tool_failed",
        "native_failure",
        "native_cancelled",
        "dispatch_admission",
        "restart_interrupted",
        "turn_interrupted",
        "consumer_failed",
        "consumer_exited",
        "consumer_not_running",
        "status_reply_failed",
        "receipt_failed",
    }
)
PROCESS_HEALTH_CODES = ERROR_CODES | {"consumer_running"}

_SCHEMA = f"""CREATE TABLE IF NOT EXISTS updates (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL, update_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL, message_date INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ({",".join(repr(state) for state in QUEUE_STATES)})),
    text TEXT, session_key TEXT, error_code TEXT, finished_at INTEGER,
    UNIQUE (bot_id, update_id))"""


REPOSITORY_CONFIRM = "repository-confirm"
REPOSITORY_CONTROLS = {
    "repository-enroll",
    "repository-revoke",
    "repository-cancel",
    REPOSITORY_CONFIRM,
}

REPOSITORY_PUBLICATION_COMMANDS = {
    "publish-push",
    "publish-approve",
    "publish-status",
}
REPOSITORY_CAPTURE_COMMANDS = {"repository-capture", "repository-capture-new"}


def repository_origin(message, *, embedded_code=False):
    """Only original, unquoted owner text can carry repository authority."""
    entities = message.get("entities", [])
    untrusted = {"blockquote", "expandable_blockquote"}
    if embedded_code:
        untrusted.update(("code", "pre"))
    return (
        "forward_origin" not in message
        and "reply_to_message" not in message
        and isinstance(entities, list)
        and all(
            isinstance(entity, dict) and entity.get("type") not in untrusted
            for entity in entities
        )
    )


def confirmed_repository_claim(db, bot, update, owner):
    return db.execute(
        "SELECT session_key FROM updates JOIN repository_origins USING (sequence) "
        "WHERE bot_id=? AND update_id=? AND user_id=? AND chat_id=? "
        "AND state='started' AND confirmed=1",
        (bot, update, owner, owner),
    ).fetchone()


def approval_reply(db, bot, update, owner):
    return db.execute(
        "SELECT delivery,response FROM approval_replies JOIN updates USING(sequence) "
        "WHERE bot_id=? AND update_id=? AND user_id=? AND chat_id=? AND state='started'",
        (bot, update, owner, owner),
    ).fetchone()


def repository_revision_claim(db, bot, update, owner, text):
    return db.execute(
        """SELECT u.session_key FROM updates u JOIN repository_prompts p
        ON p.owner=u.user_id AND p.bot=u.bot_id AND p.decision_update=u.update_id
        LEFT JOIN approval_replies r ON r.sequence=u.sequence
        LEFT JOIN repository_origins o ON o.sequence=u.sequence
        WHERE u.bot_id=? AND u.update_id=? AND u.user_id=? AND u.chat_id=?
        AND u.state='started' AND u.text=? AND p.kind='push'
        AND p.decision='revision_requested' AND json_extract(p.payload,'$.condition')=?
        AND (o.confirmed=1 OR (r.delivery=p.delivery AND r.response=u.text))""",
        (bot, update, owner, owner, text, text),
    ).fetchone()


def reply_delivery(message, owner, bot):
    reply = message.get("reply_to_message")
    if (
        not isinstance(reply, dict)
        or message.get("forward_origin")
        or reply.get("forward_origin")
    ):
        return None
    author, chat, delivery = (
        reply.get("from"),
        reply.get("chat"),
        reply.get("message_id"),
    )
    if (
        isinstance(author, dict)
        and type(author.get("id")) is int
        and author["id"] == bot
        and author.get("is_bot") is True
        and isinstance(chat, dict)
        and type(chat.get("id")) is int
        and chat["id"] == owner
        and chat.get("type") == "private"
        and type(delivery) is int
        and delivery > 0
    ):
        return delivery
    return None


def project_control(text):
    fields = text.split()
    return (
        len(fields) >= 2
        and fields[0].split("@")[0] == "/project"
        and fields[1]
        in REPOSITORY_CONTROLS
        | {
            "hold",
            "continue",
            "cancel",
            "batch-hold",
            "batch-continue",
            "batch-cancel",
        }
    )


def control_receipt(path, bot, uid, request, text_hash, *, response=None):
    """Queue-owned outcome receipt; no extra queue, schema or execution authority."""
    from emuru.vault.mutations import (
        _read_private,
        _write_new,
        directory,
        private_directory,
    )

    folder = Path(path).parent / "project-control-receipts"
    name = f"{bot}-{uid}.json"
    if any(type(value) is not int or value <= 0 for value in (bot, uid)):
        raise ValueError("Invalid control transport identity.")
    try:
        with directory(folder) as parent:
            private_directory(parent)
        value = json.loads(_read_private(folder / name, 4096))
    except FileNotFoundError:
        if response is None:
            return None
        value = {
            "schema": 1,
            "request": request,
            "text_hash": text_hash,
            "response": response,
        }
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        if len(data) > 4096 or len(response) > 3500:
            raise ValueError("Control response limit exceeded.")
        with directory(Path(path).parent) as parent:
            private_directory(parent)
            try:
                os.mkdir(folder.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            os.fsync(parent)
        with directory(folder) as parent:
            private_directory(parent)
        _write_new(folder, name, data)
        return response
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "request", "text_hash", "response"}
        or type(value["schema"]) is not int
        or value["schema"] != 1
        or value["request"] != request
        or value["text_hash"] != text_hash
        or not isinstance(value["response"], str)
        or len(value["response"]) > 3500
    ):
        raise ValueError("Control receipt bytes or identity changed.")
    return value["response"]


class QueueDiagnosticsError(RuntimeError):
    """Content-free diagnostic code; never expose database or file error text."""


def _private_files(path):
    return path, Path(str(path) + "-wal"), Path(str(path) + "-shm")


def _check_private_file(path):
    if path.is_symlink():
        raise QueueDiagnosticsError("queue_permissions_invalid")
    metadata = path.stat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE_MODE
    ):
        raise QueueDiagnosticsError("queue_permissions_invalid")


def _schema_supported(db, *, allow_empty=False):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return True
    return (
        allow_empty
        and version == 0
        and not db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    )


def _receipt_error(code):
    code = code.removesuffix(":reported") if isinstance(code, str) else None
    return code if code in ERROR_CODES else "turn_failed"


def _process_health(codes):
    if not isinstance(codes, (list, tuple)):
        raise QueueDiagnosticsError("queue_unavailable")
    return {
        code
        if isinstance(code, str) and code in PROCESS_HEALTH_CODES
        else "consumer_failed"
        for code in codes
    }


def diagnostics(path: Path, *, process_health=(), health_file: Path | None = None):
    """Read durable receipts; merge separate process health without queue mutation.

    No live queue, recovery, pruning, permission repair, or schema initialization.
    The optional health file is an input owned by the runtime, never an output.
    """
    try:
        path = Path(path).absolute()
        if path.is_symlink() or path.parent.is_symlink():
            raise QueueDiagnosticsError("queue_permissions_invalid")
        if not path.exists():
            return {"queue": "not_started", "health": ["not_started"]}
        metadata = path.parent.stat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_DIRECTORY_MODE
        ):
            raise QueueDiagnosticsError("queue_permissions_invalid")
        for candidate in _private_files(path):
            if candidate.exists() or candidate.is_symlink():
                _check_private_file(candidate)
        with (
            _diagnostic_snapshot(path) as snapshot,
            closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db,
        ):
            if not _schema_supported(db):
                raise QueueDiagnosticsError("queue_schema_unsupported")
            counts = dict(
                db.execute("SELECT state,count(*) FROM updates GROUP BY state")
            )
            if set(counts) - set(QUEUE_STATES):
                raise QueueDiagnosticsError("queue_schema_unsupported")
            health = {
                _receipt_error(raw)
                for (raw,) in db.execute(
                    "SELECT DISTINCT error_code FROM updates WHERE error_code IS NOT NULL AND state != 'queued'"
                )
            }
        health.update(_process_health(process_health))
        if health_file is not None:
            health_file = Path(health_file)
            if health_file.exists() or health_file.is_symlink():
                _check_private_file(health_file)
                health.update(
                    _process_health(json.loads(health_file.read_text())["health"])
                )
        return {"queue": counts, "health": sorted(health)}
    except QueueDiagnosticsError:
        raise
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        raise QueueDiagnosticsError("queue_unavailable") from None


@contextmanager
def _diagnostic_snapshot(path, *, descriptors=None):
    sources = (path, Path(str(path) + "-wal"))
    if descriptors is not None:
        sources = tuple(
            Path(f"/proc/self/fd/{fd}") if fd is not None else None
            for fd in descriptors
        )

    def versions():
        result = []
        for source in sources:
            if source is not None and source.exists():
                info = source.stat()
                result.append(
                    (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                )
            else:
                result.append(None)
        return result

    before = versions()
    with tempfile.TemporaryDirectory(prefix="emuru-status-") as directory:
        snapshot = Path(directory) / path.name
        for index, (source, info) in enumerate(zip(sources, before, strict=True)):
            if info is not None:
                target = Path(directory) / (path.name + ("-wal" if index else ""))
                shutil.copyfile(source, target)
                target.chmod(0o600)
        if versions() != before:
            raise QueueDiagnosticsError("queue_unavailable")
        yield snapshot


def load_telegram_settings(path: Path) -> dict:
    settings = json.loads(path.read_text(encoding="utf-8"))
    fixed = {
        "transport": "polling",
        "private_chat_only": True,
        "private_voice": True,
        "max_active_turns": 1,
        "allowed_commands": [
            "start",
            "help",
            "status",
            "new",
            "stop",
            "apply",
            "accept",
            "cancel",
            "reject",
            "propose-new",
            "revise",
            "project",
        ],
        "ambiguous_turn_recovery": "report_without_replay",
    }
    ceilings = {
        "max_message_age_seconds": 86400,
        "max_input_chars": 8000,
        "max_pending_updates": 1000,
        "poll_timeout_seconds": 25,
        "reconnect_delay_seconds": 5,
    }
    if type(settings) is not dict or set(settings) != fixed.keys() | ceilings.keys():
        raise ValueError("Unexpected Telegram transport policy fields")
    for key, expected in fixed.items():
        if type(settings[key]) is not type(expected) or settings[key] != expected:
            raise ValueError(f"Unsafe Telegram transport policy: {key}")
    for key, ceiling in ceilings.items():
        if type(settings[key]) is not int or not 1 <= settings[key] <= ceiling:
            raise ValueError(f"Telegram transport bound must be 1..{ceiling}: {key}")
    return settings


class QueueFull(RuntimeError):
    """Do not return a polling batch whose accepted input cannot be committed."""


def admit_update(update, owner_id, settings, now, bot_username="", bot_id=None):
    """Normalize owner text, voice or proposal buttons before any Hermes handler."""
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError("A single positive owner ID is required")
    if type(update) is not dict or type(update.get("update_id")) is not int:
        return None
    if set(update) == {"update_id", "callback_query"}:
        query = update["callback_query"]
        if not isinstance(query, dict):
            return None
        message, sender = query.get("message"), query.get("from")
        author = message.get("from") if isinstance(message, dict) else None
        data = str(query.get("data", ""))
        action = re.fullmatch(r"emuru:([ar]):([0-9a-f]{32}):([0-9a-f]{16})", data)
        repository = re.fullmatch(r"emuru:repo:([ar]):([0-9a-f]{32})", data)
        if (
            not (action or repository)
            or not isinstance(message, dict)
            or not isinstance(sender, dict)
            or not isinstance(author, dict)
            or sender.get("id") != owner_id
            or type(sender.get("id")) is not int
            or sender.get("is_bot") is not False
            or not isinstance(query.get("id"), str)
            or not query["id"]
            or author.get("id") != bot_id
            or author.get("is_bot") is not True
            or type(bot_id) is not int
            or message.get("forward_origin")
        ):
            return None
        if repository:
            text = f"/accept {repository[1]} {repository[2]}"
        else:
            text = (
                f"/apply {action[2]} writers-paused {action[3]}"
                if action[1] == "a"
                else f"/cancel {action[2]} {action[3]}"
            )
        return admit_update(
            {
                "update_id": update["update_id"],
                "message": {
                    "message_id": message.get("message_id"),
                    "date": int(now),
                    "chat": message.get("chat"),
                    "from": sender,
                    "text": text,
                },
            },
            owner_id,
            settings,
            now,
            bot_username,
            bot_id,
        )
    if update["update_id"] < 0 or set(update) != {"update_id", "message"}:
        return None
    msg = update.get("message")
    if type(msg) is not dict:
        return None
    chat, sender = msg.get("chat"), msg.get("from")
    if type(chat) is not dict or type(sender) is not dict:
        return None
    if (
        chat.get("type") != "private"
        or type(chat.get("id")) is not int
        or chat["id"] != owner_id
        or type(sender.get("id")) is not int
        or sender["id"] != owner_id
        or sender.get("is_bot") is not False
    ):
        return None
    text, date, mid = msg.get("text"), msg.get("date"), msg.get("message_id")
    if (
        type(mid) is not int
        or mid <= 0
        or type(date) is not int
        or not -300 <= now - date <= settings["max_message_age_seconds"]
    ):
        return None
    service_flags = {
        "channel_chat_created",
        "delete_chat_photo",
        "group_chat_created",
        "supergroup_chat_created",
    }
    if any(msg.get(flag, False) is not False for flag in service_flags):
        return None
    if "voice" in msg:
        voice = msg["voice"]
        file_id = voice.get("file_id") if isinstance(voice, dict) else None
        if (
            not settings["private_voice"]
            or type(bot_id) is not int
            or bot_id <= 0
            or set(msg)
            - service_flags
            - {"message_id", "date", "chat", "from", "voice", "has_protected_content"}
            or not isinstance(file_id, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", file_id)
        ):
            return None
        # Reserved queue encoding. /voice is never an admitted text command.
        return {
            "update_id": update["update_id"],
            "message": {**msg, "text": "/voice " + file_id},
        }
    if (
        type(text) is not str
        or not text.strip()
        or len(text) > settings["max_input_chars"]
    ):
        return None
    permitted = {
        "message_id",
        "date",
        "chat",
        "from",
        "text",
        "entities",
        "link_preview_options",
        "reply_to_message",
        "forward_origin",
        "has_protected_content",
    } | service_flags
    if set(msg) - permitted:
        return None
    reply = msg.get("reply_to_message")
    if isinstance(reply, dict) and not text.lstrip().startswith("/"):
        reply_text = str(reply.get("text", reply.get("caption", "")))
        header = re.fullmatch(
            r"EMURU approval: ([0-9a-f]{32})",
            reply_text.split("\n", 1)[0],
        )
        if reply_text.startswith("EMURU approval:") and header is None:
            return None
        author, reply_chat = reply.get("from", {}), reply.get("chat", {})
        if (
            header
            and type(bot_id) is int
            and isinstance(author, dict)
            and isinstance(reply_chat, dict)
            and type(reply.get("message_id")) is int
            and reply["message_id"] > 0
            and type(author.get("id")) is int
            and author.get("id") == bot_id
            and author.get("is_bot") is True
            and reply_chat.get("id") == owner_id
            and type(reply_chat.get("id")) is int
            and reply_chat.get("type") == "private"
            and not reply.get("forward_origin")
            and not msg.get("forward_origin")
        ):
            response = text.strip().casefold()
            version = re.search(r"(?m)^Revision: ([0-9a-f]{16})$", reply_text)
            if version:
                text = proposal_response(header[1], version[1], text)
            elif response == "approve, writers paused":
                text = f"/apply {header[1]} writers-paused"
            elif response in {"no", "reject", "cancel"}:
                text = f"/cancel {header[1]}"
            elif response in {"yes", "accept", "approve", "ok", "okay"}:
                text = f"/apply {header[1]}"
            else:
                text = f"/revise {header[1]} {text.strip()}"
            if len(text) > settings["max_input_chars"]:
                return None
    if (
        (
            msg.get("forward_origin")
            or reply is not None
            and reply_delivery(msg, owner_id, bot_id) is None
        )
        and not text.startswith("/")
        and proposal_response("", "", text).startswith(("/apply", "/cancel"))
    ):
        return None
    entities = []
    if text.lstrip().startswith("/"):
        command = re.fullmatch(
            r"/([a-z]+(?:-[a-z]+)*)(?:@([A-Za-z0-9_]+))?(?:\s.*)?", text, re.DOTALL
        )
        if (
            command is None
            or command[1] not in settings["allowed_commands"]
            or command[2]
            and command[2].lower() != bot_username.lower()
            or command is not None
            and command[1] in {"apply", "cancel", "reject", "revise", "project", "stop"}
            and msg.get("forward_origin")
        ):
            return None
        if (
            command[1] == "stop"
            or command[1] == "project"
            and (
                REPOSITORY_CONTROLS
                | REPOSITORY_CAPTURE_COMMANDS
                | REPOSITORY_PUBLICATION_COMMANDS
                | {"repository-created"}
            ).intersection(text.split()[1:2])
        ) and not repository_origin(msg):
            return None
        entities = [
            {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
        ]
    return {
        "update_id": update["update_id"],
        "message": {
            "message_id": mid,
            "date": date,
            "chat": {"id": owner_id, "type": "private"},
            "from": {"id": owner_id, "is_bot": False, "first_name": "Owner"},
            "text": text,
            "entities": entities,
        },
    }


def proposal_response(identity, version, text):
    response = text.strip().casefold().rstrip(".! ")
    if re.fullmatch(
        r"(?:yes[, ]+)?(?:i )?(?:accept|approve)(?: (?:the proposal|these changes|the changes|it))?",
        response,
    ) or response in {
        "yes",
        "ok",
        "okay",
        "approve, writers paused",
    }:
        return f"/apply {identity} writers-paused {version}"
    if (
        re.fullmatch(
            r"(?:no[, ]+)?(?:i )?(?:reject|decline|cancel)(?: (?:the proposal|these changes|the changes|it))?",
            response,
        )
        or response == "no"
    ):
        return f"/cancel {identity} {version}"
    return f"/revise {identity} {text.strip()}"


def as_update(row):
    """Rebuild minimal native Telegram JSON from a trusted queue envelope."""
    text = row["text"]
    entities = (
        [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if text.startswith("/")
        else []
    )
    return {
        "update_id": row["update_id"],
        "message": {
            "message_id": row["message_id"],
            "date": row["message_date"],
            "chat": {"id": row["chat_id"], "type": "private"},
            "from": {"id": row["user_id"], "is_bot": False, "first_name": "Owner"},
            **(
                {"voice": {"file_id": text[7:]}}
                if text.startswith("/voice ")
                else {"text": text, "entities": entities}
            ),
        },
    }


def safe_error_code(error):
    if isinstance(error, TimeoutError):
        return "turn_timeout"
    if isinstance(error, sqlite3.Error):
        return "queue_database_error"
    return "turn_failed"


class TelegramQueue:
    """Durable FIFO admission, keyed only by (bot_id, update_id).

    Terminal receipts live seven days; active work is never pruned or replayed.
    Recovery holds the launcher's process lock (or acquires the same lock itself).
    """

    def __init__(self, path, settings, owner_id, *, clock=time.time, lock_fd=None):
        if type(owner_id) is not int or owner_id <= 0:
            raise ValueError("A single positive owner ID is required")
        self.settings, self.owner_id, self.clock = settings, owner_id, clock
        self.path = Path(path)
        self._lock_fd, self._owns_lock = lock_fd, False
        os.umask(0o077)
        self.path.parent.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
        if self.path.parent.is_symlink():
            raise ValueError("Queue directory must not be a symlink")
        os.chmod(self.path.parent, PRIVATE_DIRECTORY_MODE)
        for private in _private_files(self.path):
            if private.is_symlink():
                raise ValueError("Queue files must not be symlinks")
            if private.exists():
                os.chmod(private, PRIVATE_FILE_MODE)
        fd = os.open(
            self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, PRIVATE_FILE_MODE
        )
        os.fchmod(fd, PRIVATE_FILE_MODE)
        os.close(fd)
        self.db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA busy_timeout=5000")
            if not _schema_supported(self.db, allow_empty=True):
                raise RuntimeError(
                    "Unsupported Telegram queue schema; preserve the database for review"
                )
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            with self.transaction():
                self.db.execute(_SCHEMA)
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS turn_effects (sequence INTEGER PRIMARY KEY, tools_started INTEGER NOT NULL)"
                )
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS repository_origins "
                    "(sequence INTEGER PRIMARY KEY, confirmed INTEGER NOT NULL DEFAULT 0)"
                )
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS repository_prompts (
                        id TEXT PRIMARY KEY, owner INTEGER NOT NULL, bot INTEGER NOT NULL,
                        source TEXT NOT NULL, source_update INTEGER NOT NULL,
                        kind TEXT NOT NULL, payload TEXT NOT NULL, expires INTEGER NOT NULL,
                        delivery INTEGER, sent_at INTEGER, decision TEXT, decision_update INTEGER,
                        UNIQUE (owner, bot, source), UNIQUE (owner, bot, decision_update)
                    )
                """)
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS approval_replies (
                        sequence INTEGER PRIMARY KEY, delivery INTEGER NOT NULL,
                        response TEXT NOT NULL
                    )
                """)
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS publication_confirmations (
                        preview TEXT PRIMARY KEY, owner INTEGER NOT NULL, bot INTEGER NOT NULL
                    )
                """)
                self.db.execute(
                    "CREATE INDEX IF NOT EXISTS pending_updates ON updates(bot_id,state,sequence)"
                )
                self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        except BaseException:
            self.db.close()
            raise

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def now(self):
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("Invalid transport clock")
        return now

    def _prune(self, now):
        folder = self.path.parent / "project-control-receipts"
        if folder.exists() or folder.is_symlink():
            from emuru.vault.mutations import directory, private_directory

            with directory(folder) as parent:
                private_directory(parent)
                for row in self.db.execute(
                    "SELECT bot_id,update_id FROM updates WHERE state NOT IN ('queued','started') AND finished_at < ?",
                    (now - 7 * 86400,),
                ):
                    try:
                        os.unlink(f"{row[0]}-{row[1]}.json", dir_fd=parent)
                    except FileNotFoundError:
                        pass
                os.fsync(parent)
        self.db.execute(
            """DELETE FROM updates WHERE state NOT IN ('queued','started')
            AND finished_at < ?""",
            (now - 7 * 86400,),
        )
        self.db.execute(
            "DELETE FROM turn_effects WHERE sequence NOT IN (SELECT sequence FROM updates)"
        )
        self.db.execute(
            "DELETE FROM repository_origins WHERE sequence NOT IN (SELECT sequence FROM updates)"
        )
        self.db.execute(
            "DELETE FROM approval_replies WHERE sequence NOT IN (SELECT sequence FROM updates)"
        )

    def stage(self, bot, updates, bot_username="", *, receive=False):
        """Commit a whole fetched batch in returned order, or none. Return admission states."""
        if type(bot) is not int or bot <= 0:
            raise ValueError("Invalid bot identity")
        now, states = self.now(), []
        pending_count: int | None = None
        with self.transaction():
            self._prune(now)
            for raw in updates:
                original = type(raw) is dict and type(raw.get("message")) is dict
                if type(raw) is dict and "bot_id" in raw:
                    expected = {
                        "bot_id",
                        "update_id",
                        "chat_id",
                        "chat_type",
                        "user_id",
                        "is_bot",
                        "message_id",
                        "message_date",
                        "text",
                    }
                    if (
                        set(raw) != expected
                        or type(raw["bot_id"]) is not int
                        or raw["bot_id"] != bot
                    ):
                        states.append(None)
                        continue
                    raw = {
                        "update_id": raw["update_id"],
                        "message": {
                            "message_id": raw["message_id"],
                            "date": raw["message_date"],
                            "chat": {"id": raw["chat_id"], "type": raw["chat_type"]},
                            "from": {"id": raw["user_id"], "is_bot": raw["is_bot"]},
                            "text": raw["text"],
                        },
                    }
                payload = admit_update(
                    raw, self.owner_id, self.settings, now, bot_username, bot
                )
                if payload is None:
                    states.append(None)
                    continue
                if receive and (
                    "callback_query" in raw
                    and payload["message"]["text"].startswith(("/apply ", "/cancel "))
                    or isinstance(raw.get("message", {}).get("reply_to_message"), dict)
                    and not raw["message"]["text"].lstrip().startswith("/")
                    and payload["message"]["text"].startswith(
                        ("/apply ", "/cancel ", "/revise ")
                    )
                ):
                    states.append(None)
                    continue
                existing = self.db.execute(
                    "SELECT state FROM updates WHERE bot_id=? AND update_id=?",
                    (bot, payload["update_id"]),
                ).fetchone()
                if existing:
                    states.append(existing["state"])
                    continue
                if pending_count is None:
                    pending_count = self.db.execute(
                        "SELECT count(*) FROM updates WHERE state IN ('queued','started')"
                    ).fetchone()[0]
                if pending_count >= self.settings["max_pending_updates"]:
                    raise QueueFull("Telegram durable queue is full; intake stopped")
                msg = payload["message"]
                needs_receipt = receive and not msg["text"].startswith("/")
                sequence = self.db.execute(
                    """INSERT INTO updates(bot_id,update_id,chat_id,user_id,message_id,
                    message_date,received_at,state,text,error_code) VALUES(?,?,?,?,?,?,?,'queued',?,?)""",
                    (
                        bot,
                        payload["update_id"],
                        msg["chat"]["id"],
                        msg["from"]["id"],
                        msg["message_id"],
                        msg["date"],
                        int(now),
                        msg["text"],
                        "receipt_pending" if needs_receipt else None,
                    ),
                ).lastrowid
                fields = msg["text"].split(maxsplit=2)
                source = raw.get("message", {})
                if receive and (delivery := reply_delivery(source, self.owner_id, bot)):
                    self.db.execute(
                        "INSERT INTO approval_replies VALUES (?,?,?)",
                        (sequence, delivery, source["text"]),
                    )
                confirms_repository = (
                    (project_control(msg["text"]) and fields[1] == REPOSITORY_CONFIRM)
                    or (
                        len(fields) >= 2
                        and fields[0].split("@")[0] == "/project"
                        and fields[1]
                        in REPOSITORY_PUBLICATION_COMMANDS | {"repository-created"}
                    )
                    or (
                        len(fields) == 1
                        and fields[0].split("@")[0] in {"/accept", "/reject"}
                    )
                )
                if receive and (
                    original
                    and (needs_receipt or confirms_repository)
                    and repository_origin(raw["message"], embedded_code=True)
                    or "callback_query" in raw
                    and fields[0] == "/accept"
                ):
                    self.db.execute(
                        "INSERT INTO repository_origins(sequence,confirmed) VALUES (?,?)",
                        (sequence, int(not needs_receipt)),
                    )
                pending_count += 1
                states.append("queued")
        return states

    def claim_receipt(self, bot):
        with self.transaction():
            row = self.db.execute(
                "SELECT sequence, update_id, text, EXISTS(SELECT 1 FROM repository_origins "
                "WHERE repository_origins.sequence=updates.sequence) AS original "
                "FROM updates WHERE bot_id=? AND user_id=? "
                "AND chat_id=? AND state='queued' AND error_code='receipt_pending' "
                "AND message_date>=? ORDER BY sequence LIMIT 1",
                (
                    bot,
                    self.owner_id,
                    self.owner_id,
                    self.now() - self.settings["max_message_age_seconds"],
                ),
            ).fetchone()
            if row:
                self.db.execute(
                    "UPDATE updates SET error_code='receipt_sending' WHERE sequence=?",
                    (row["sequence"],),
                )
            return row

    def repository_receipt(self, bot, update):
        return (
            confirmed_repository_claim(self.db, bot, update, self.owner_id) is not None
        )

    def approval_reply(self, bot, update):
        return approval_reply(self.db, bot, update, self.owner_id)

    def finish_receipt(self, sequence, *, delivered, proceed=True):
        if delivered and proceed:
            self.db.execute(
                "UPDATE updates SET error_code='receipt_delivered' WHERE sequence=? AND error_code='receipt_sending'",
                (sequence,),
            )
        elif delivered:
            self.db.execute(
                "UPDATE updates SET state='completed',text=NULL,error_code=NULL,"
                "finished_at=? WHERE sequence=? AND error_code='receipt_sending'",
                (int(self.now()), sequence),
            )
        else:
            self.db.execute(
                "UPDATE updates SET state='failed',text=NULL,error_code='receipt_failed',"
                "finished_at=? WHERE sequence=? AND error_code='receipt_sending'",
                (int(self.now()), sequence),
            )

    def recover(self, *, receive=False):
        """Lock before changing any crash-interrupted claims. Never requeue them."""
        if self._lock_fd is None:
            self._lock_fd = os.open(
                self.path.parent / "instance.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                PRIVATE_FILE_MODE,
            )
            self._owns_lock = True
        expected = (self.path.parent / "instance.lock").stat()
        actual = os.fstat(self._lock_fd)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise RuntimeError("Recovery requires the queue's lifetime process lock")
        os.fchmod(self._lock_fd, PRIVATE_FILE_MODE)
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.transaction():
            if receive:
                self.db.execute(
                    "UPDATE updates SET error_code='receipt_pending' WHERE state='queued' "
                    "AND error_code IS NULL AND substr(text,1,1) != '/'"
                )
            self.db.execute(
                "UPDATE updates SET state='failed',text=NULL,error_code='receipt_failed',finished_at=? "
                "WHERE state='queued' AND error_code='receipt_sending'",
                (int(self.now()),),
            )
            self.db.execute(
                """UPDATE updates SET state='queued',error_code=NULL
                WHERE state='started' AND EXISTS (
                    SELECT 1 FROM repository_prompts p
                    WHERE p.owner=updates.user_id AND p.owner=updates.chat_id
                    AND p.bot=updates.bot_id AND p.decision_update=updates.update_id
                    AND p.kind IN ('note','push') AND p.decision='revision_requested'
                    AND p.expires>? AND json_type(p.payload,'$.handoff_started') IS NULL
                ) AND EXISTS (
                    SELECT 1 FROM turn_effects e WHERE e.sequence=updates.sequence
                    AND e.tools_started=0
                )""",
                (int(self.now()),),
            )
            self.db.execute(
                """UPDATE updates SET state='interrupted',text=NULL,
                error_code='restart_interrupted',finished_at=? WHERE state='started'""",
                (int(self.now()),),
            )

    def claim(self, bot, bot_username="", *, session_key=None, local_status=False):
        """Atomically start the oldest fresh request with a stable native session route."""
        with self.transaction():
            if (
                not local_status
                and self.db.execute(
                    "SELECT 1 FROM updates WHERE state='started' LIMIT 1"
                ).fetchone()
            ):
                return None
            while True:
                rows = self.db.execute(
                    "SELECT * FROM updates WHERE bot_id=? AND state='queued' ORDER BY sequence",
                    (bot,),
                )
                row = next(
                    (
                        row
                        for row in rows
                        if not local_status
                        or project_control(row["text"])
                        or row["text"].split(maxsplit=1)[0].lower()
                        in {
                            "/status",
                            "/status@" + bot_username.lower(),
                            "/stop",
                            "/stop@" + bot_username.lower(),
                        }
                    ),
                    None,
                )
                if row is None:
                    return None
                now = self.now()
                payload = admit_update(
                    as_update(row), self.owner_id, self.settings, now, bot_username, bot
                )
                if payload is None:
                    state = (
                        "expired"
                        if now - row["message_date"]
                        > self.settings["max_message_age_seconds"]
                        else "rejected"
                    )
                    self.db.execute(
                        "UPDATE updates SET state=?,text=NULL,error_code='dispatch_admission',finished_at=? WHERE sequence=?",
                        (state, int(now), row["sequence"]),
                    )
                    continue
                if row["error_code"] in {"receipt_pending", "receipt_sending"}:
                    return None
                route = session_key(payload) if callable(session_key) else session_key
                if route is not None and (type(route) is not str or not route):
                    raise ValueError("Invalid native session route")
                self.db.execute(
                    "UPDATE updates SET state='started',session_key=?,error_code=NULL WHERE sequence=? AND state='queued'",
                    (route, row["sequence"]),
                )
                if row["error_code"] == "receipt_delivered":
                    self.db.execute(
                        "UPDATE repository_origins SET confirmed=1 WHERE sequence=?",
                        (row["sequence"],),
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO turn_effects(sequence,tools_started) VALUES(?,0)",
                    (row["sequence"],),
                )
                return {
                    **dict(row),
                    "state": "started",
                    "session_key": route,
                    "error_code": None,
                }

    def mark_tools_started(self, bot, uid):
        """Commit before dispatch, including executor threads; unknown effects stay unsafe."""
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "UPDATE turn_effects SET tools_started=1 WHERE sequence IN "
                "(SELECT sequence FROM updates WHERE bot_id=? AND update_id=? AND state='started')",
                (bot, uid),
            )
            db.commit()

    def terminal_notice(self, bot, uid):
        failure = self.db.execute(
            "SELECT error_code FROM updates WHERE bot_id=? AND update_id=?", (bot, uid)
        ).fetchone()
        if failure and _receipt_error(failure[0]) == "receipt_failed":
            return "I couldn't confirm that my acknowledgement reached you. I paused before starting."
        row = self.db.execute(
            "SELECT tools_started FROM turn_effects JOIN updates USING(sequence) "
            "WHERE bot_id=? AND update_id=?",
            (bot, uid),
        ).fetchone()
        if row is not None and row["tools_started"] == 0:
            return "I can’t reach a model right now, so I couldn’t carry out this request. Please try again later."
        return "I couldn’t finish this request. Some actions may already have completed; please check before trying again."

    def finish(self, sequence, success, error_code=None):
        state = "completed" if success else "failed"
        self.db.execute(
            """UPDATE updates SET state=?,text=NULL,error_code=?,finished_at=?
            WHERE sequence=? AND state='started'""",
            (
                state,
                None if success else (error_code or "turn_failed"),
                int(self.now()),
                sequence,
            ),
        )

    def mark_interrupted(self, sequence):
        self.db.execute(
            """UPDATE updates SET state='interrupted',text=NULL,
            error_code='turn_interrupted',finished_at=? WHERE sequence=? AND state='started'""",
            (int(self.now()), sequence),
        )

    def claim_report(self, bot):
        """One notice attempt per terminal failure, containing identity but no request body."""
        with self.transaction():
            row = self.db.execute(
                """SELECT * FROM updates WHERE bot_id=? AND user_id=? AND chat_id=?
                AND state IN ('failed','interrupted') AND error_code NOT LIKE '%:reported'
                ORDER BY sequence LIMIT 1""",
                (bot, self.owner_id, self.owner_id),
            ).fetchone()
            if row:
                self.db.execute(
                    "UPDATE updates SET error_code=error_code || ':reported' WHERE sequence=?",
                    (row["sequence"],),
                )
            return dict(row) if row else None

    def status(self):
        return dict(
            self.db.execute("SELECT state,count(*) FROM updates GROUP BY state")
        )

    def close(self):
        self.db.close()
        if self._owns_lock and self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
