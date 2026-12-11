"""Exact, one-use publication previews and the App publisher's effect journal."""

import http.client
import json
import re
import sqlite3
import time
from contextlib import closing

from emuru.projects import github_app
from emuru.projects.scout import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_TOTAL_BYTES,
    digest,
    selected_path,
)

ZERO = "0" * 40
MAX_RECONCILIATION_PACK = MAX_TOTAL_BYTES + 1024 * 1024


class PublicationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise PublicationError(message)


def branch_name(value):
    require(
        isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,149}", value)
        and not value.startswith("refs/")
        and value != "HEAD"
        and ".." not in value
        and all(
            part and not part.startswith(".") and not part.endswith((".", ".lock"))
            for part in value.split("/")
        ),
        "Supply an exact branch name.",
    )
    return value


def working_branch(value):
    require(branch_name(value).casefold() != "main", "The main branch is protected.")
    return value


def requested_branches(goal):
    return {
        branch.removesuffix(".")
        for branch in re.findall(
            r"\b(?:on|onto|to|in|use|using)\s+(?:(?:a|the)\s+)?(?:working\s+)?"
            r"branch\s+(?:(?:called|named)\s+)?"
            r"([a-zA-Z0-9][a-zA-Z0-9_./-]*)(?=\s|[,!?]|$)",
            goal,
            re.IGNORECASE,
        )
    }


def requested_branch(goal):
    choices = requested_branches(goal)
    if len(choices) == 1:
        return choices.pop()
    return None


def validate_binding(binding):
    require(
        type(binding) is dict
        and binding.keys()
        == {
            "attempt",
            "evidence",
            "baseline",
            "owner",
            "bot",
            "policy",
            "policy_expires",
            "seed",
        }
        and (
            binding["seed"] is None
            or type(binding["seed"]) is dict
            and binding["seed"].keys() == {"commit", "repository"}
            and isinstance(binding["seed"]["commit"], str)
            and len(binding["seed"]["commit"]) < 512
            and isinstance(binding["seed"]["repository"], str)
            and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", binding["seed"]["repository"])
        )
        and all(
            isinstance(binding[k], str)
            and re.fullmatch(rf"[0-9a-f]{{{size}}}", binding[k])
            for k, size in (("attempt", 32), ("baseline", 40), ("evidence", 64))
        )
        and all(
            type(binding[k]) is int and binding[k] > 0
            for k in ("owner", "bot", "policy", "policy_expires")
        ),
        "Publication requires a bound reviewed repository result.",
    )


class Publisher:
    def __init__(self, directory, remote, *, clock=time.time):
        self.path = directory / "publication.sqlite"
        self.remote = remote
        self.clock = clock
        with closing(self.connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS credential_hold (slot INTEGER PRIMARY KEY CHECK (slot=1), expires REAL NOT NULL)"
            )
            db.execute("""
                CREATE TABLE IF NOT EXISTS previews (
                    id TEXT PRIMARY KEY, effect TEXT NOT NULL,
                    changes TEXT NOT NULL, branch TEXT NOT NULL,
                    preview_request TEXT NOT NULL UNIQUE,
                    approval_request TEXT UNIQUE,
                    receipt TEXT, state TEXT NOT NULL CHECK (state IN ('preview', 'uncertain', 'published'))
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS http_receipts (
                    preview TEXT PRIMARY KEY, operation TEXT NOT NULL,
                    status INTEGER NOT NULL, request_id TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS http_receipt_errors (
                    preview TEXT PRIMARY KEY, error TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS creations (
                    name TEXT PRIMARY KEY COLLATE NOCASE,
                    approval TEXT NOT NULL UNIQUE, private INTEGER NOT NULL,
                    repository_id INTEGER UNIQUE, rejected INTEGER NOT NULL DEFAULT 0
                )
            """)
            self.discard_expired_payloads(db)

    def creation_row(self, name):
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT * FROM creations WHERE name=?", (name,)
            ).fetchone()

    def for_creation(self, name, repository_id):
        row = self.creation_row(github_app.repository_name(name))
        require(
            row is not None
            and not row["rejected"]
            and type(repository_id) is int
            and row["repository_id"] == repository_id,
            "The publication repository does not match a confirmed creation.",
        )
        return Publisher(
            self.path.parent,
            self.remote.for_repository(row["name"], repository_id),
            clock=self.clock,
        )

    def creation_status(self, name):
        row = self.creation_row(github_app.repository_name(name))
        if row is None:
            return {"status": "unknown"}
        report = {"repository": f"{github_app.OWNER}/{row['name']}"}
        if row["rejected"]:
            return report | {"status": "rejected"}
        if row["repository_id"] is None:
            return report | {"status": "uncertain"}
        report["repository_id"] = row["repository_id"]
        report["approval"] = row["approval"]
        try:
            self.remote_call(
                self.remote.verify_created, row["name"], row["repository_id"]
            )
        except (
            OSError,
            ValueError,
            LookupError,
            http.client.HTTPException,
            github_app.QualificationError,
        ):
            return report | {"status": "selection_required"}
        return report | {"status": "created"}

    def create(self, name, private, identifier, *, guard=None):
        github_app.repository_name(name)
        require(
            type(private) is bool
            and isinstance(identifier, str)
            and re.fullmatch(r"[0-9a-f]{32}", identifier),
            "Invalid repository creation approval.",
        )
        if self.creation_row(name) is not None:
            return self.creation_status(name)

        def claim():
            if guard is not None:
                guard(identifier)
            with closing(self.connect()) as db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO creations (name, approval, private) VALUES (?, ?, ?)",
                    (name, identifier, private),
                )
                require(inserted.rowcount == 1, "Repository creation already claimed.")

        def record(repository_id):
            with closing(self.connect()) as db:
                db.execute(
                    "UPDATE creations SET repository_id=? WHERE approval=?",
                    (repository_id, identifier),
                )

        try:
            self.remote_call(self.remote.create, name, private, claim, record)
        except github_app.APIStatusError as error:
            if error.status == 422:
                with closing(self.connect()) as db:
                    db.execute(
                        "UPDATE creations SET rejected=1 WHERE approval=? AND repository_id IS NULL",
                        (identifier,),
                    )
            if self.creation_row(name) is None:
                raise
        except (
            OSError,
            ValueError,
            LookupError,
            http.client.HTTPException,
            github_app.QualificationError,
        ):
            if self.creation_row(name) is None:
                raise
        return self.creation_status(name)

    def require_creation_identity(self):
        row = self.creation_row(self.remote.name)
        require(
            row is None or row["repository_id"] == self.remote.repository_id,
            "Configured repository does not match a confirmed creation receipt.",
        )

    def discard_expired_payloads(self, db):
        db.execute(
            """
            UPDATE previews SET changes='{}' WHERE state='preview' AND changes!='{}' AND json_extract(effect, '$.operation')='push'
            AND min(json_extract(effect, '$.issued') + 300, json_extract(effect, '$.policy_expires')) <= ?
            """,
            (self.clock(),),
        )

    def remote_call(self, operation, *args):
        with closing(self.connect()) as db:
            hold = db.execute(
                "SELECT expires FROM credential_hold WHERE slot=1"
            ).fetchone()
        require(
            not hold or self.clock() >= hold["expires"],
            "Publication credentials are fenced after unconfirmed token revocation.",
        )
        try:
            return operation(*args)
        except github_app.TokenRevocationError as error:
            with closing(self.connect()) as db:
                db.execute(
                    "INSERT INTO credential_hold VALUES (1, ?) ON CONFLICT(slot) DO UPDATE SET expires=max(expires, excluded.expires)",
                    (error.expires,),
                )
            raise

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.execute("PRAGMA max_page_count=16384")
        db.execute("PRAGMA secure_delete=ON")
        db.row_factory = sqlite3.Row
        return db

    def row(self, identifier):
        require(
            isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{64}", identifier),
            "Supply the exact publication preview digest.",
        )
        with closing(self.connect()) as db:
            row = db.execute(
                """
                SELECT previews.*, http_receipts.operation AS http_operation,
                       http_receipts.status AS http_status, http_receipts.request_id,
                       http_receipt_errors.error AS http_error
                FROM previews LEFT JOIN http_receipts ON previews.id=http_receipts.preview
                LEFT JOIN http_receipt_errors ON previews.id=http_receipt_errors.preview
                WHERE previews.id=?
                """,
                (identifier,),
            ).fetchone()
        require(row is not None, "Unknown publication preview.")
        effect = json.loads(row["effect"])
        require(digest(effect) == identifier, "Publication preview digest changed.")
        return row, effect

    def matches_remote(self, effect):
        return (
            effect["repository_id"] == self.remote.repository_id
            and effect["repository"] == f"{github_app.OWNER}/{self.remote.name}"
        )

    def managed_tip(self, branch):
        with closing(self.connect()) as db:
            row = db.execute(
                """
                SELECT id FROM previews
                WHERE branch=? AND state IN ('uncertain', 'published')
                    AND json_extract(effect, '$.operation')='push'
                    AND json_extract(effect, '$.repository_id')=?
                ORDER BY rowid DESC LIMIT 1
                """,
                (branch, self.remote.repository_id),
            ).fetchone()
        if row is None:
            return None
        row, effect = self.row(row["id"])
        receipt = json.loads(row["receipt"]) if row["receipt"] else {}
        require(
            row["state"] == "published"
            and self.matches_remote(effect)
            and receipt.get("actor") == github_app.BOT
            and receipt.get("commit") == effect["commit"],
            "The previous managed publication must be confirmed first.",
        )
        return effect

    def reconcile_branch(self, branch, baseline, owner, bot, *, verify_write=False):
        working_branch(branch)
        require(
            isinstance(baseline, str) and re.fullmatch(r"[a-f0-9]{40}", baseline),
            "The managed checkout baseline is invalid.",
        )
        tip = self.managed_tip(branch)
        if tip is not None:
            require(
                (tip["owner"], tip["bot"]) == (owner, bot)
                and baseline in (tip["baseline"], tip["commit"]),
                "The managed checkout does not match the confirmed publication.",
            )
        if verify_write:
            self.remote_call(
                self.remote.verify_created, self.remote.name, self.remote.repository_id
            )
        return self.remote_call(
            self.remote.reconcile_branch,
            branch,
            baseline,
            tip["commit"] if tip else ZERO,
        )

    def require_managed_head(self, effect):
        if self.creation_row(self.remote.name) is not None:
            tip = self.managed_tip(effect["branch"])
            expected = tip["commit"] if tip else ZERO
            require(
                effect["expected"] == expected
                and (
                    effect["baseline"] == expected
                    if tip
                    else effect["seed"] is not None
                ),
                "Managed branch head differs from its last confirmed publication.",
            )

    def preview(self, binding, target, changes, request):
        validate_binding(binding)
        require(target.get("operation") == "push", "Only branch push is supported.")
        self.require_creation_identity()
        with closing(self.connect()) as db:
            self.discard_expired_payloads(db)
            previous = db.execute(
                "SELECT id FROM previews WHERE preview_request=?", (request,)
            ).fetchone()
        if previous is not None:
            row, effect = self.row(previous["id"])
            require(
                self.matches_remote(effect)
                and {key: effect.get(key) for key in binding} == binding
                and all(effect.get(key) == value for key, value in target.items())
                and digest(changes) == effect["changes_sha256"],
                "Publication request was already bound to another preview.",
            )
            return self.report(row, effect)
        effect = (
            binding
            | target
            | {
                "issued": int(self.clock()),
                "request_digest": digest(request),
                "repository": f"{github_app.OWNER}/{self.remote.name}",
                "repository_id": self.remote.repository_id,
                "changes_sha256": digest(changes),
                "actor": github_app.BOT,
            }
        )
        require(set(target) == {"operation", "branch"}, "Unsupported push preview.")
        working_branch(target["branch"])
        require(
            type(changes) is dict and 1 <= len(changes) <= MAX_FILES,
            "Publication requires bounded reviewed file changes.",
        )
        require(
            all(
                selected_path(name) == name
                and type(body) is str
                and "\x00" not in body
                and len(body.encode()) <= MAX_FILE_BYTES
                for name, body in changes.items()
            )
            and sum(len(body.encode()) for body in changes.values()) <= MAX_TOTAL_BYTES,
            "Publication includes invalid reviewed file changes.",
        )
        effect["files"] = sorted(changes)
        effect.update(self.remote_call(self.remote.prepare_push, effect, changes))
        self.require_managed_head(effect)
        identifier = digest(effect)
        with closing(self.connect()) as db:
            db.execute(
                "INSERT INTO previews (id, effect, changes, branch, preview_request, state) VALUES (?, ?, ?, ?, ?, 'preview')",
                (
                    identifier,
                    json.dumps(effect),
                    json.dumps(changes),
                    effect["branch"],
                    request,
                ),
            )
        return self.report(*self.row(identifier))

    def record_http(self, identifier, operation, status, request_id):
        with closing(self.connect()) as db:
            db.execute(
                "INSERT OR IGNORE INTO http_receipts VALUES (?, ?, ?, ?)",
                (identifier, operation, status, request_id),
            )

    def approve(self, identifier, binding, request, *, ci_disabled, guard=None):
        validate_binding(binding)
        row, effect = self.row(identifier)
        require(
            {key: effect.get(key) for key in binding} == binding,
            "Publication owner, enrollment or reviewed evidence changed.",
        )
        if row["state"] != "preview":
            return self.report(row, effect)
        require(effect["operation"] == "push", "Only branch push is supported.")
        require(
            self.matches_remote(effect), "Publication repository configuration changed."
        )
        self.require_creation_identity()
        working_branch(effect["branch"])
        self.require_managed_head(effect)
        require(ci_disabled is True, "Confirm privileged CI is disabled.")
        require(
            request != row["preview_request"],
            "Publication requires separate owner approval.",
        )
        require(
            effect["issued"]
            <= self.clock()
            < min(effect["issued"] + 300, binding["policy_expires"]),
            "Publication preview expired.",
        )
        changes = json.loads(row["changes"])
        require(
            digest(changes) == effect["changes_sha256"],
            "Stored publication changes differ from the preview.",
        )

        def claim(deadline=None):
            if guard is not None:
                guard(identifier)
            now = self.clock()
            require(
                effect["issued"]
                <= now
                < min(effect["issued"] + 300, binding["policy_expires"]),
                "Publication preview expired.",
            )
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                require(
                    deadline is None or time.monotonic() < deadline,
                    "Publication ruleset check expired.",
                )
                claimed = db.execute(
                    """
                    UPDATE previews SET approval_request=?, state='uncertain', changes='{}'
                    WHERE id=? AND state='preview' AND approval_request IS NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM previews WHERE branch=? AND state='uncertain'
                        AND json_extract(effect, '$.operation')='push'
                        AND json_extract(effect, '$.repository_id')=?
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM previews WHERE preview_request=? OR approval_request=?
                    )
                    """,
                    (
                        request,
                        identifier,
                        effect["branch"],
                        effect["repository_id"],
                        request,
                        request,
                    ),
                )
                require(
                    claimed.rowcount == 1,
                    "Publication already claimed or another effect on these refs is uncertain.",
                )

        observer = github_app.publication_response.set(
            lambda *response: self.record_http(identifier, *response)
        )
        try:
            receipt = self.remote_call(self.remote.push, effect, changes, claim)
        except Exception:
            current = self.row(identifier)
            if current[0]["state"] == "uncertain":
                return self.report(*current)
            raise
        finally:
            github_app.publication_response.reset(observer)
        return self.finish(identifier, receipt)

    def finish(self, identifier, receipt):
        if receipt is not None:
            _, effect = self.row(identifier)
            require(
                self.matches_remote(effect),
                "Publication repository configuration changed.",
            )
            with closing(self.connect()) as db:
                db.execute(
                    """
                    UPDATE previews SET state='published', receipt=?, changes='{}'
                    WHERE id=? AND state='uncertain' AND json_extract(effect, '$.operation')='push'
                    """,
                    (json.dumps(receipt), identifier),
                )
        return self.report(*self.row(identifier))

    def status(self, identifier, owner, bot):
        row, effect = self.row(identifier)
        require(
            (effect["owner"], effect["bot"]) == (owner, bot),
            "Unknown publication preview.",
        )
        if (
            row["state"] == "uncertain"
            and effect["operation"] == "push"
            and self.matches_remote(effect)
        ):
            try:
                return self.finish(
                    identifier, self.remote_call(self.remote.find_push, effect)
                )
            except (OSError, PublicationError, github_app.QualificationError):
                pass
        return self.report(row, effect)

    @staticmethod
    def report(row, effect):
        return effect | {
            "id": row["id"],
            "status": row["state"],
            "receipt": json.loads(row["receipt"]) if row["receipt"] else None,
            "http": {
                "operation": row["http_operation"],
                "status": row["http_status"],
                "request_id": row["request_id"],
                **(
                    {"error": json.loads(row["http_error"])}
                    if row["http_error"]
                    else {}
                ),
            }
            if row["http_status"]
            else None,
        }
