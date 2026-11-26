"""Exact, one-use publication previews and the App publisher's effect journal."""

import json
import logging
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext

from emuru.projects import github_app
from emuru.projects.scout import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_TOTAL_BYTES,
    digest,
    selected_path,
)

MAX_PR_ATTEMPTS = 3
PR_DIAGNOSTIC_TTL = 7 * 24 * 60 * 60
MAX_PR_DIAGNOSTICS = 64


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
        and ".." not in value
        and all(
            part and not part.startswith(".") and not part.endswith((".", ".lock"))
            for part in value.split("/")
        ),
        "Supply an exact branch name.",
    )
    return value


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
        self.diagnostics_path = directory / "private-pr-diagnostics.sqlite"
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
            self.discard_expired_payloads(db)
        self.prune_pr_diagnostics()

    def prune_pr_diagnostics(self):
        if not self.diagnostics_path.exists():
            return
        try:
            with self.connect_diagnostics() as db:
                db.execute(
                    "DELETE FROM private_pr_diagnostics WHERE retained_at <= ?",
                    (int(self.clock()) - PR_DIAGNOSTIC_TTL,),
                )
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Private PR diagnostic cleanup failed.")

    @contextmanager
    def connect_diagnostics(self):
        with closing(
            sqlite3.connect(self.diagnostics_path, isolation_level=None)
        ) as db:
            db.execute("PRAGMA max_page_count=256")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("""
                CREATE TABLE IF NOT EXISTS private_pr_diagnostics (
                    preview TEXT PRIMARY KEY, retained_at INTEGER NOT NULL,
                    messages TEXT NOT NULL
                )
            """)
            yield db

    def discard_expired_payloads(self, db):
        db.execute(
            """
            UPDATE previews SET changes='{}' WHERE state='preview' AND changes!='{}'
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

    def row(self, identifier, connection=None):
        require(
            isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{64}", identifier),
            "Supply the exact publication preview digest.",
        )
        with (
            closing(self.connect()) if connection is None else nullcontext(connection)
        ) as db:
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
        require(
            digest(effect) == identifier
            and effect["repository_id"] == self.remote.repository_id
            and effect["repository"] == f"{github_app.OWNER}/{self.remote.name}",
            "Publication preview differs from the configured repository.",
        )
        return row, effect

    def preview(self, binding, target, changes, request):
        validate_binding(binding)
        operation = target.get("operation")
        with closing(self.connect()) as db:
            self.discard_expired_payloads(db)
            previous = db.execute(
                "SELECT id FROM previews WHERE preview_request=?", (request,)
            ).fetchone()
        if previous is not None:
            row, effect = self.row(previous["id"])
            require(
                {key: effect.get(key) for key in binding} == binding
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
        if operation == "push":
            require(set(target) == {"operation", "branch"}, "Unsupported push preview.")
            branch_name(target["branch"])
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
                and sum(len(body.encode()) for body in changes.values())
                <= MAX_TOTAL_BYTES,
                "Publication includes invalid reviewed file changes.",
            )
            effect.update(self.remote_call(self.remote.prepare_push, effect, changes))
        elif operation == "pr":
            require(
                set(target) - {"recovery_of"}
                == {"operation", "base", "push", "title", "body"}
                and not changes,
                "Unsupported pull request preview.",
            )
            branch_name(target["base"])
            row, push = self.row(target["push"])
            require(
                row["state"] == "published"
                and push["operation"] == "push"
                and target["base"] != push["branch"]
                and {key: push.get(key) for key in binding} == binding,
                "PR requires a verified push of this exact reviewed result.",
            )
            require(
                isinstance(target["title"], str)
                and re.fullmatch(r"[^\x00-\x1f\x7f]{1,200}", target["title"])
                and target["title"] == target["title"].strip()
                and isinstance(target["body"], str)
                and "\x00" not in target["body"]
                and len(target["body"].encode()) <= 6000,
                "Supply the exact PR title and body.",
            )
            effect.update(branch=push["branch"], commit=push["commit"])
            effect["base_commit"] = self.remote_call(
                self.remote.verify_locked_head, effect
            )
            if "recovery_of" in target:
                self.require_recovery(effect)
        else:
            raise PublicationError(
                "Only branch push and pull request creation are supported."
            )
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

    def require_recovery(self, effect):
        with closing(self.connect()) as db:
            self.recovery_lineage(db, effect)
        self.remote_call(self.remote.require_no_pr, effect)

    def recovery_lineage(self, db, effect):
        if "recovery_of" not in effect:
            return []
        predecessor = effect["recovery_of"]
        require(
            isinstance(predecessor, str), "Supply the exact publication preview digest."
        )
        used = db.execute(
            """
            SELECT 1 FROM previews WHERE approval_request IS NOT NULL
            AND json_extract(effect, '$.recovery_of')=?
            """,
            (predecessor,),
        ).fetchone()
        require(not used, "A recovery approval was already consumed for this claim.")
        lineage = []
        while predecessor is not None:
            require(
                len(lineage) < MAX_PR_ATTEMPTS - 1 and predecessor not in lineage,
                "Pull request recovery attempt limit reached.",
            )
            row, earlier = self.row(predecessor, db)
            status = row["http_status"]
            require(
                row["state"] == "uncertain"
                and row["approval_request"] is not None
                and (status is None or 400 <= status <= 599)
                and earlier["operation"] == "pr"
                and self.clock() >= earlier["issued"] + 600
                and earlier.get("base_commit", effect["base_commit"])
                == effect["base_commit"]
                and all(
                    earlier.get(key) == value
                    for key, value in effect.items()
                    if key
                    not in {"issued", "request_digest", "recovery_of", "base_commit"}
                ),
                "Recovery requires an unchanged, expired, uncertain PR approval with an eligible HTTP outcome.",
            )
            lineage.append(predecessor)
            predecessor = earlier.get("recovery_of")
        return lineage

    def record_http(
        self, identifier, operation, status, request_id, error=None, messages=()
    ):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if error is None:
                db.execute(
                    """
                    INSERT INTO http_receipts VALUES (?, ?, ?, ?)
                    ON CONFLICT(preview) DO UPDATE SET status=excluded.status,
                        request_id=excluded.request_id WHERE http_receipts.status=0
                    """,
                    (identifier, operation, status, request_id),
                )
                return
            saved = db.execute(
                """
                INSERT OR IGNORE INTO http_receipt_errors
                SELECT preview, ? FROM http_receipts
                WHERE preview=? AND operation=? AND status=? AND request_id IS ?
                """,
                (json.dumps(error), identifier, operation, status, request_id),
            )
        # Diagnostic failures must leave the HTTP receipt and consumed claim intact.
        if saved.rowcount and messages:
            self.record_pr_diagnostic(identifier, messages)

    def record_pr_diagnostic(self, identifier, messages):
        try:
            with self.connect_diagnostics() as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO private_pr_diagnostics VALUES (?, ?, ?)",
                    (
                        identifier,
                        int(self.clock()),
                        json.dumps(messages, ensure_ascii=False),
                    ),
                )
                db.execute(
                    """
                    DELETE FROM private_pr_diagnostics WHERE preview IN (
                        SELECT preview FROM private_pr_diagnostics
                        ORDER BY retained_at DESC, rowid DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (MAX_PR_DIAGNOSTICS,),
                )
        except sqlite3.Error:
            logging.getLogger(__name__).warning(
                "Private PR diagnostic persistence failed."
            )

    def approve(
        self, identifier, binding, request, *, ci_disabled, head_locked, guard=None
    ):
        validate_binding(binding)
        row, effect = self.row(identifier)
        require(
            {key: effect.get(key) for key in binding} == binding,
            "Publication owner, enrollment or reviewed evidence changed.",
        )
        if row["state"] != "preview":
            return self.report(row, effect)
        require(
            ci_disabled is True
            and (effect["operation"] != "pr" or head_locked is True),
            "Confirm CI is disabled and, for PR creation, that the head lock has no bypass actors.",
        )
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
        if "recovery_of" in effect:
            self.require_recovery(effect)

        def claim():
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
                lineage = self.recovery_lineage(db, effect)
                claimed = db.execute(
                    """
                    UPDATE previews SET approval_request=?, state='uncertain', changes='{}'
                    WHERE id=? AND state='preview' AND approval_request IS NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM previews WHERE branch=? AND state='uncertain'
                        AND id NOT IN (SELECT value FROM json_each(?))
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM previews WHERE preview_request=? OR approval_request=?
                    )
                    """,
                    (
                        request,
                        identifier,
                        effect["branch"],
                        json.dumps(lineage),
                        request,
                        request,
                    ),
                )
                require(
                    claimed.rowcount == 1,
                    "Publication already claimed or another effect on these refs is uncertain.",
                )
                if effect["operation"] == "pr":
                    db.execute(
                        "INSERT INTO http_receipts VALUES (?, 'PR creation', 0, NULL)",
                        (identifier,),
                    )

        observer = github_app.publication_response.set(
            lambda *response: self.record_http(identifier, *response)
        )
        try:
            operation = (
                self.remote.push
                if effect["operation"] == "push"
                else self.remote.pull_request
            )
            receipt = self.remote_call(operation, effect, changes, claim)
        except Exception:
            # A written claim is the irreversible boundary. Never retry the write.
            current = self.row(identifier)
            if current[0]["state"] == "uncertain":
                return self.report(*current)
            raise
        finally:
            github_app.publication_response.reset(observer)
        return self.finish(identifier, receipt)

    def finish(self, identifier, receipt):
        if receipt is not None:
            with closing(self.connect()) as db:
                db.execute(
                    """
                    UPDATE previews SET state='published', receipt=?, changes='{}'
                    WHERE id=? AND state='uncertain' AND NOT EXISTS (
                        SELECT 1 FROM previews AS successor WHERE approval_request IS NOT NULL
                        AND json_extract(successor.effect, '$.recovery_of')=?
                    )
                    """,
                    (json.dumps(receipt), identifier, identifier),
                )
        return self.report(*self.row(identifier))

    def status(self, identifier, owner, bot):
        row, effect = self.row(identifier)
        require(
            (effect["owner"], effect["bot"]) == (owner, bot),
            "Unknown publication preview.",
        )
        if row["state"] == "uncertain":
            with closing(self.connect()) as db:
                successor = db.execute(
                    """
                    SELECT id FROM previews WHERE approval_request IS NOT NULL
                    AND json_extract(effect, '$.recovery_of')=?
                    """,
                    (identifier,),
                ).fetchone()
            if successor:
                return self.report(row, effect) | {"recovery_claim": successor["id"]}
            try:
                reconcile = (
                    self.remote.find_push
                    if effect["operation"] == "push"
                    else self.remote.find_pr
                )
                return self.finish(identifier, self.remote_call(reconcile, effect))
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
