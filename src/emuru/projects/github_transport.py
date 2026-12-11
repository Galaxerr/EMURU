"""GitHub App transport for one configured repository."""

import base64
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from emuru.projects import github_app as app
from emuru.projects import ruleset_verifier
from emuru.projects.process_limits import bounded_process
from emuru.projects.repository_publication import (
    MAX_RECONCILIATION_PACK,
    ZERO,
    branch_name,
    working_branch,
)
from emuru.projects.scout import digest

BOT_EMAIL = f"{app.BOT_ID}+{app.BOT}@users.noreply.github.com"
DEFAULT_LOCK_PUSH_WINDOW = 5


@contextmanager
def isolated_git(token):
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

        def git(*args, data=None, date=None, output_limit=None):
            if output_limit is not None:
                result = bounded_process(
                    ["/usr/bin/git", "--git-dir", directory, *args],
                    data,
                    25,
                    output_limit,
                    env=env
                    | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": ""},
                    binary=True,
                )
                app.require(result["exit_code"] == 0, "Managed Git export failed.")
                return result["stdout"]
            command = [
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
            ]
            result = subprocess.run(
                command,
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

    def for_repository(self, name, repository_id):
        return GitHub(name, repository_id, **self.options)

    def create(self, name, private, claim, record):
        app.create_repository(name, private, claim, record, **self.options)

    def verify_created(self, name, repository_id):
        with app.publication_token(
            app.APP_ID, name, repository_id, "push", **self.options
        ):
            pass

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

    def default_branch(self, token, git, effect):
        branch = working_branch(effect["branch"])
        metadata = self.call(token, "")
        app.require(
            app.repository_matches(metadata, self.name, self.repository_id)
            and effect["repository_id"] == self.repository_id
            and effect["repository"] == f"{app.OWNER}/{self.name}",
            "Publication repository identity changed.",
        )
        default = branch_name(metadata.get("default_branch"))
        app.require(branch != default, "The current default branch is protected.")
        rows = git("ls-remote", "--symref", self.url, "HEAD").splitlines()
        app.require(
            len(rows) == 2
            and rows[0] == f"ref: refs/heads/{default}\tHEAD".encode()
            and re.fullmatch(rb"[0-9a-f]{40}\tHEAD", rows[1])
            and not rows[1].startswith(ZERO.encode()),
            "Remote default branch cannot be verified.",
        )
        return default

    def require_default_lock(self, token, default):
        rules = self.call(token, f"/rules/branches/{quote(default, safe='')}")
        repository = f"{app.OWNER}/{self.name}"
        for rule in rules:
            rule_id = rule.get("ruleset_id")
            if rule.get("type") != "update" or type(rule_id) is not int or rule_id <= 0:
                continue
            ruleset = self.call(token, f"/rulesets/{rule_id}?includes_parents=false")
            version = ruleset_verifier.ruleset_version(ruleset, repository, rule_id)
            if version is None:
                continue
            proof = {
                "repository": repository,
                "repository_id": self.repository_id,
                "default": default,
                "ruleset_id": rule_id,
                "version": version,
            }
            if ruleset.get("bypass_actors") == []:
                return digest(proof)
            if "bypass_actors" not in ruleset:
                try:
                    if ruleset_verifier.verify(proof):
                        return digest(proof)
                except (OSError, ValueError):
                    pass
        raise app.QualificationError(
            "Updating an existing branch requires a verified default-branch ruleset without bypass actors."
        )

    def check_working_branch(self, branch):
        with self.token("read") as token, isolated_git(token) as git:
            self.checked_head(token, git, branch)

    def checked_head(self, token, git, branch):
        effect = {
            "branch": branch,
            "repository": f"{app.OWNER}/{self.name}",
            "repository_id": self.repository_id,
        }
        default = self.default_branch(token, git, effect)
        path = quote(branch, safe="")
        app.require(
            not self.call(token, f"/rules/branches/{path}"),
            "The requested branch has a protected ruleset.",
        )
        head = self.head(git, branch)
        if head != ZERO:
            metadata = self.call(token, f"/branches/{path}")
            app.require(
                metadata["protected"] is False and metadata["commit"]["sha"] == head,
                "The requested branch is protected or changed.",
            )
            self.require_default_lock(token, default)
        return head

    def reconcile_branch(self, branch, baseline, expected):
        with self.token("read") as token, isolated_git(token) as git:
            head = self.checked_head(token, git, branch)
            app.require(
                head == expected,
                "The managed branch moved since its last confirmed publication.",
            )
            result = {"status": "permitted"}
            if head != ZERO and head != baseline:
                git("fetch", "--quiet", "--depth=2", "--no-tags", self.url, head)
                app.require(
                    git("rev-list", "--parents", "-n1", head).decode().split()
                    == [head, baseline],
                    "The published commit does not directly extend the managed baseline.",
                )
                pack = git(
                    "pack-objects",
                    "--stdout",
                    "--revs",
                    "--window=0",
                    data=f"{head}\n^{baseline}\n".encode(),
                    output_limit=MAX_RECONCILIATION_PACK,
                )
                result.update(commit=head, pack=base64.b64encode(pack).decode("ascii"))
            return result

    def prepare_push(self, effect, changes):
        with self.token("read") as token, isolated_git(token) as git:
            default = self.default_branch(token, git, effect)
            expected = self.head(git, effect["branch"])
            app.require(
                expected in {ZERO, effect["baseline"]},
                "Publication branch head differs from the reviewed baseline.",
            )
            commit = self.build(git, effect, changes)
            prepared = {"expected": expected, "commit": commit, "default": default}
            if expected != ZERO:
                prepared["default_lock"] = self.require_default_lock(token, default)
        return prepared

    def push(self, effect, changes, claim):
        working_branch(effect["branch"])
        app.require(
            digest(changes) == effect["changes_sha256"],
            "Publication bytes differ from the approved review.",
        )
        with self.token("push") as token, isolated_git(token) as git:
            current = self.head(git, effect["branch"])
            app.require(
                current == effect["expected"], "Publication branch head is stale."
            )
            commit = self.build(git, effect, changes)
            app.require(commit == effect["commit"], "Reviewed commit has changed.")
            ref = f"refs/heads/{effect['branch']}"
            expected = "" if current == ZERO else current
            app.require(
                current in {ZERO, effect["baseline"]},
                "Non-fast-forward publication refused.",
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
            default = self.default_branch(token, git, effect)
            app.require(
                default == effect.get("default"),
                "Remote default branch changed since review.",
            )
            if current != ZERO:
                app.require(
                    self.require_default_lock(token, default)
                    == effect.get("default_lock"),
                    "Default-branch ruleset changed since review.",
                )
                deadline = time.monotonic() + DEFAULT_LOCK_PUSH_WINDOW
                claim(deadline)
                app.require(
                    time.monotonic() < deadline, "Publication ruleset check expired."
                )
            else:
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
                {
                    "activity": matches[0]["id"],
                    "actor": app.BOT,
                    "commit": effect["commit"],
                }
                if len(matches) == 1
                else None
            )
