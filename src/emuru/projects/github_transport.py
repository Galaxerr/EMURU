"""GitHub App transport for one configured repository."""

import base64
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from emuru.projects import github_app as app

BOT_EMAIL = f"{app.BOT_ID}+{app.BOT}@users.noreply.github.com"
ZERO = "0" * 40


@contextmanager
def isolated_git(token):
    # Git reads its Authorization header from an anonymous file, outside argv/env.
    with (
        tempfile.TemporaryDirectory() as directory,
        os.fdopen(os.memfd_create("git-config"), "wb+") as config,
    ):
        auth = base64.b64encode(f"x-access-token:{token}".encode())
        config.write(
            b'[http "https://github.com/"]\nextraHeader = Authorization: Basic '
            + auth
            + b"\n"
        )
        config.flush()
        fd = config.fileno()
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": f"/proc/self/fd/{fd}",
            "GIT_TEMPLATE_DIR": "/nonexistent",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_AUTHOR_NAME": app.BOT,
            "GIT_AUTHOR_EMAIL": BOT_EMAIL,
            "GIT_COMMITTER_NAME": app.BOT,
            "GIT_COMMITTER_EMAIL": BOT_EMAIL,
        }

        def git(*args, data=None, date=None):
            result = subprocess.run(
                [
                    "/usr/bin/git",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "protocol.version=2",
                    *args,
                ],
                cwd=directory,
                env=env
                | (
                    {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
                    if date
                    else {}
                ),
                pass_fds=(fd,),
                input=data if data is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=25,
                check=False,
            )
            if result.returncode:
                raise app.QualificationError(
                    "Isolated Git operation refused or unavailable."
                )
            return result.stdout

        git("init", "--quiet", "--bare", "--object-format=sha1", str(Path(directory)))
        yield git


class GitHub:
    def __init__(
        self, name, repository_id, *, request=app.api, signer=app.sign_jwt, clock=None
    ):
        self.name = name
        self.repository_id = repository_id
        self.path = f"/repos/{app.OWNER}/{name}"
        self.url = f"https://github.com/{app.OWNER}/{name}.git"
        self.request = request
        self.options = {"request": request, "signer": signer}
        if clock is not None:
            self.options["clock"] = clock

    def token(self, operation):
        return app.publication_token(
            app.APP_ID, self.name, self.repository_id, operation, **self.options
        )

    def call(self, token, suffix, *, method="GET", body=None, status=200):
        return self.request(
            method, self.path + suffix, bearer=token, body=body, status=status
        )

    def head(self, git, branch):
        ref = f"refs/heads/{branch}"
        rows = git("ls-remote", "--refs", self.url, ref).splitlines()
        if not rows:
            return ZERO
        sha, returned_ref = rows[0].decode("ascii").split("\t")
        app.require(
            len(rows) == 1
            and returned_ref == ref
            and re.fullmatch(r"[0-9a-f]{40}", sha),
            "GitHub returned an unexpected branch reference.",
        )
        return sha

    def build(self, git, effect, changes):
        base = effect["baseline"]
        if effect["seed"] is None:
            git("fetch", "--quiet", "--depth=1", "--no-tags", self.url, base)
        else:
            seed = effect["seed"]
            blob = (
                git(
                    "hash-object",
                    "-w",
                    "--stdin",
                    data=f"# {seed['repository']}\n".encode(),
                )
                .decode()
                .strip()
            )
            tree = (
                git("mktree", data=f"100644 blob {blob}\tREADME.md\n".encode())
                .decode()
                .strip()
            )
            identity = r"EMURU <emuru@localhost> [0-9]+ [+-][0-9]{4}"
            app.require(
                re.fullmatch(
                    rf"tree {tree}\nauthor {identity}\ncommitter {identity}\n\nInitialize local project\n",
                    seed["commit"],
                )
                and git(
                    "hash-object",
                    "-w",
                    "-t",
                    "commit",
                    "--stdin",
                    data=seed["commit"].encode(),
                )
                .decode()
                .strip()
                == base,
                "Local Git seed differs from the verified initialization.",
            )
        git("read-tree", base)
        for path, body in changes.items():
            row = git("--literal-pathspecs", "ls-tree", "-z", base, "--", path)
            mode = "100644"
            if row:
                mode, kind, _ = row.split(b"\t", 1)[0].decode("ascii").split()
                app.require(
                    kind == "blob" and mode in {"100644", "100755"},
                    "Publication can only change regular files.",
                )
            blob = (
                git("hash-object", "-w", "--stdin", data=body.encode()).decode().strip()
            )
            git("update-index", "--add", "--cacheinfo", mode, blob, path)
        tree = git("write-tree").decode().strip()
        return (
            git(
                "commit-tree",
                tree,
                "-p",
                base,
                data=f"EMURU reviewed repository change\n\nEvidence: {effect['evidence']}\n".encode(),
                date=datetime.fromtimestamp(effect["issued"], UTC).isoformat(),
            )
            .decode()
            .strip()
        )

    def prepare_push(self, effect, changes):
        with self.token("read") as token, isolated_git(token) as git:
            expected = self.head(git, effect["branch"])
            app.require(
                expected in {ZERO, effect["baseline"]},
                "Publication branch head differs from the reviewed baseline.",
            )
            commit = self.build(git, effect, changes)
        return {"expected": expected, "commit": commit}

    def push(self, effect, changes, claim):
        with self.token("push") as token, isolated_git(token) as git:
            current = self.head(git, effect["branch"])
            app.require(
                current == effect["expected"], "Publication branch head is stale."
            )
            branch = quote(effect["branch"], safe="")
            app.require(
                not self.call(token, f"/rules/branches/{branch}"),
                "Publication refuses protected branch rules.",
            )
            if current != ZERO:
                metadata = self.call(token, f"/branches/{branch}")
                app.require(
                    metadata["protected"] is False
                    and metadata["commit"]["sha"] == current,
                    "Publication branch is protected or stale.",
                )
            commit = self.build(git, effect, changes)
            app.require(commit == effect["commit"], "Reviewed commit has changed.")
            ref = f"refs/heads/{effect['branch']}"
            expected = "" if current == ZERO else current
            # The lease sets the expected old SHA. The only allowed update is a
            # single child of that SHA, or a new ref. There is no history rewrite.
            app.require(
                current in {ZERO, effect["baseline"]},
                "Non-fast-forward publication refused.",
            )
            claim()
            git(
                "push",
                "--porcelain",
                f"--force-with-lease={ref}:{expected}",
                self.url,
                f"{commit}:{ref}",
            )
        return self.find_push(effect)

    def find_push(self, effect):
        suffix = "/activity?" + urlencode(
            {"ref": f"refs/heads/{effect['branch']}", "per_page": 50}
        )
        with self.token("read") as token:
            rows = self.call(token, suffix)
            matches = []
            for row in rows:
                if (
                    row["before"] != effect["expected"]
                    or row["after"] != effect["commit"]
                    or row["ref"] != f"refs/heads/{effect['branch']}"
                ):
                    continue
                if "activity_type" in row:
                    kind, actor, when = (
                        row["activity_type"],
                        row["actor"],
                        row["timestamp"],
                    )
                    push_types = {"push", "branch_creation"}
                else:
                    kind, actor, when = (
                        row["push_type"],
                        row["pusher"],
                        row["pushed_at"],
                    )
                    push_types = {"normal", "branch_creation"}
                if (
                    kind in push_types
                    and actor["id"] == app.BOT_ID
                    and actor["login"] == app.BOT
                    and datetime.fromisoformat(when).timestamp() >= effect["issued"]
                ):
                    matches.append(row)
            return (
                {"activity": matches[0]["id"], "actor": app.BOT}
                if len(matches) == 1
                else None
            )

    def verify_locked_head(self, effect):
        branch = quote(effect["branch"], safe="")
        with self.token("read") as token, isolated_git(token) as git:
            rules = self.call(token, f"/rules/branches/{branch}")
            app.require(
                any(
                    rule["type"] == "update"
                    and not rule.get("parameters", {}).get(
                        "update_allows_fetch_and_merge", False
                    )
                    for rule in rules
                )
                and any(rule["type"] == "deletion" for rule in rules),
                "PR head requires active update and deletion restrictions.",
            )
            app.require(
                self.head(git, effect["branch"]) == effect["commit"],
                "PR branch head is stale.",
            )
            base = self.head(git, effect["base"])
            app.require(base != ZERO, "PR base branch is missing.")
            app.require(base == effect.get("base_commit", base), "PR base changed.")
            return base

    def matching_pr(self, effect, row):
        return (
            row["head"]["ref"] == effect["branch"]
            and row["head"]["sha"] == effect["commit"]
            and (row["head"]["repo"] or {}).get("id") == self.repository_id
            and row["base"]["ref"] == effect["base"]
            and (row["base"]["repo"] or {}).get("id") == self.repository_id
            and row["title"] == effect["title"]
            and (row["body"] or "") == effect["body"]
            and row["user"]["id"] == app.BOT_ID
            and row["user"]["login"] == app.BOT
            and datetime.fromisoformat(row["created_at"]).timestamp()
            >= effect["issued"]
        )

    def pull_request(self, effect, _, claim):
        with self.token("pr") as token:
            app.require(
                self.pull_requests(token, effect) == [],
                "A pull request already exists for these refs.",
            )
            self.verify_locked_head(effect)
            claim()
            row = self.call(
                token,
                "/pulls",
                method="POST",
                status=201,
                body={
                    "head": effect["branch"],
                    "base": effect["base"],
                    "title": effect["title"],
                    "body": effect["body"],
                },
            )
            app.require(
                self.matching_pr(effect, row),
                "GitHub pull request identity differs from the approved preview.",
            )
            return self.pr_receipt(row)

    def pr_receipt(self, row):
        return {
            "number": row["number"],
            "id": row["id"],
            "actor": app.BOT,
            "url": f"https://github.com/{app.OWNER}/{self.name}/pull/{row['number']}",
            "sha": row["head"]["sha"],
        }

    def pull_requests(self, token, effect, *, exact_base=True):
        filters = {"state": "all", "head": f"{app.OWNER}:{effect['branch']}"}
        if exact_base:
            filters["base"] = effect["base"]
        query = urlencode(filters)
        return self.call(token, "/pulls?" + query)

    def require_no_pr(self, effect):
        with self.token("pr-read") as token:
            app.require(
                self.pull_requests(token, effect, exact_base=False) == []
                and self.call(token, f"/commits/{effect['commit']}/pulls") == [],
                "PR recovery requires GitHub to show no PR for this head or commit.",
            )

    def find_pr(self, effect):
        with self.token("pr-read") as token:
            matches = [
                row
                for row in self.pull_requests(token, effect)
                if self.matching_pr(effect, row)
            ]
        if len(matches) != 1:
            return None
        return self.pr_receipt(matches[0])
