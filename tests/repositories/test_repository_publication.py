"""Disposable publisher transport and durable approval tests."""

import json
import sqlite3
import time
from contextlib import closing, nullcontext
from unittest.mock import Mock

import pytest

from emuru.projects import github_app, github_transport
from emuru.projects.github_app import QualificationError
from emuru.projects.github_transport import ZERO
from emuru.projects.repository_publication import Publisher
from emuru.projects.scout import digest

COMMIT = "a" * 40
BASELINE = "b" * 40
BINDING = {
    "attempt": "d" * 32,
    "evidence": "e" * 64,
    "baseline": BASELINE,
    "owner": 12,
    "bot": 34,
    "policy": 56,
    "policy_expires": 4102444800,
    "seed": None,
}


class Endpoint:
    name = "project"
    repository_id = 72

    def __init__(self):
        self.pushed = 0
        self.stale = False
        self.lost = False

    def prepare_push(self, effect, changes):
        return {"expected": ZERO, "commit": COMMIT}

    def push(self, effect, changes, claim):
        if self.stale:
            raise QualificationError("Publication branch head is stale.")
        claim()
        self.pushed += 1
        if self.lost:
            raise OSError("response lost")
        return self.find_push(effect)

    def find_push(self, effect):
        return {"activity": 123, "actor": "emuru-bot[bot]"} if self.pushed else None


@pytest.fixture
def setup(tmp_path):
    remote = Endpoint()
    return Publisher(tmp_path, remote), remote, tmp_path


def push_preview(publisher):
    return publisher.preview(
        BINDING,
        {"operation": "push", "branch": "publication/fixture"},
        {"app.py": "pass\n"},
        "request-1",
    )


def approve(publisher, preview, request="request-2"):
    return publisher.approve(
        preview["id"],
        BINDING,
        request,
        ci_disabled=True,
    )


def test_branch_preflight_refuses_rules_before_preparation(monkeypatch):
    remote = github_transport.GitHub("project", 72)
    monkeypatch.setattr(remote, "token", lambda operation: nullcontext("fixture"))
    monkeypatch.setattr(
        github_transport, "isolated_git", lambda token: nullcontext(None)
    )
    monkeypatch.setattr(remote, "default_branch", lambda *args: "main")
    head = Mock(return_value=ZERO)
    monkeypatch.setattr(remote, "head", head)
    rules = Mock(return_value=[{"type": "update"}])
    monkeypatch.setattr(remote, "call", rules)
    with pytest.raises(QualificationError, match="protected ruleset"):
        remote.check_working_branch("publication/fixture")
    head.assert_not_called()
    rules.return_value = []
    remote.check_working_branch("publication/fixture")
    head.assert_called_once_with(None, "publication/fixture")


def test_pr_preview_is_refused_before_remote_access(setup):
    publisher, endpoint, _ = setup
    remote = Mock(wraps=endpoint, name=endpoint.name, repository_id=72)
    remote.name = endpoint.name
    publisher.remote = remote
    with pytest.raises(ValueError, match="Only branch push"):
        publisher.preview(BINDING, {"operation": "pr", "base": "main"}, {}, "retired")
    assert remote.mock_calls == []


def test_push_reconciles_after_restart_without_repeating_write(setup):
    publisher, endpoint, state = setup
    push = push_preview(publisher)
    assert push["commit"] == COMMIT
    endpoint.lost = True
    assert approve(publisher, push)["status"] == "uncertain"

    restarted = Publisher(state, endpoint)
    assert restarted.status(push["id"], 12, 34)["status"] == "published"
    assert approve(restarted, push)["status"] == "published"
    assert endpoint.pushed == 1


@pytest.mark.parametrize("status", ["preview", "uncertain", "published"])
def test_upgrade_preserves_local_pr_history_without_remote_calls(setup, status):
    publisher, endpoint, state = setup
    push = push_preview(publisher)
    effect = {
        key: value
        for key, value in push.items()
        if key not in {"id", "status", "receipt", "http", "expected"}
    } | {
        "operation": "pr",
        "push": push["id"],
        "base": "main",
        "title": "Historical title",
        "body": "Historical body",
        "changes_sha256": digest({}),
    }
    identifier = digest(effect)
    receipt = {"id": 234, "number": 5, "actor": github_app.BOT}
    approval = "legacy-accept" if status != "preview" else None
    with closing(sqlite3.connect(publisher.path)) as db, db:
        db.execute(
            "INSERT INTO previews VALUES (?, ?, '{}', ?, 'legacy', ?, ?, ?)",
            (
                identifier,
                json.dumps(effect),
                effect["branch"],
                approval,
                json.dumps(receipt) if status == "published" else None,
                status,
            ),
        )
        if status != "preview":
            db.execute(
                "INSERT INTO http_receipts VALUES (?, 'PR creation', 201, 'ABC')",
                (identifier,),
            )
    remote = Mock(wraps=endpoint, name=endpoint.name, repository_id=72)
    remote.name = endpoint.name
    restarted = Publisher(state, remote)
    historical = restarted.status(identifier, 12, 34)
    assert historical["status"] == status
    assert historical["receipt"] == (receipt if status == "published" else None)
    if approval:
        assert historical["http"] == {
            "operation": "PR creation",
            "status": 201,
            "request_id": "ABC",
        }
        assert approve(restarted, historical) == historical
    else:
        with pytest.raises(ValueError, match="Only branch push"):
            approve(restarted, historical)
    assert restarted.row(identifier)[0]["approval_request"] == approval
    assert remote.mock_calls == []


@pytest.mark.parametrize(
    "mutation", ["bad-evidence", "bad-owner", "no-ci", "stale", "expired"]
)
def test_publication_refuses_changed_or_stale_authority(setup, monkeypatch, mutation):
    publisher, endpoint, _ = setup
    preview = push_preview(publisher)
    binding = BINDING.copy()
    ci_disabled = mutation != "no-ci"
    if mutation == "bad-evidence":
        binding["evidence"] = "f" * 64
    if mutation == "bad-owner":
        binding["owner"] += 1
    if mutation == "stale":
        endpoint.stale = True
    if mutation == "expired":
        monkeypatch.setattr(publisher, "clock", lambda: time.time() + 3600)
    with pytest.raises((ValueError, QualificationError)):
        publisher.approve(
            preview["id"],
            binding,
            "request-2",
            ci_disabled=ci_disabled,
        )
    assert endpoint.pushed == 0


def test_workflow_and_ref_substitution_are_refused(setup):
    publisher, endpoint, _ = setup
    for branch, paths in (
        ("refs/tags/fixture", {"app.py": "pass"}),
        ("publication/fixture", {".github/workflows/build.yml": "bad"}),
    ):
        with pytest.raises(ValueError):
            publisher.preview(
                BINDING, {"operation": "push", "branch": branch}, paths, "request-1"
            )
    assert not endpoint.pushed


@pytest.mark.parametrize(
    "scenario",
    [
        "existing",
        "empty",
        "protected",
        "race",
        "default",
        "default-changed",
        "working-head",
        "guarded-head",
        "guarded-head-race",
    ],
)
def test_disposable_git_ref_and_bot_attribution(tmp_path, monkeypatch, scenario):
    import os
    import subprocess
    from contextlib import nullcontext

    from emuru.projects import github_app
    from emuru.projects.github_transport import BOT_EMAIL, GitHub

    work, remote, state = (tmp_path / d for d in ("work", "origin.git", "state"))
    work.mkdir()
    state.mkdir()
    sentinel = "personal-credential-must-not-leak"
    monkeypatch.setenv("GH_TOKEN", sentinel)
    monkeypatch.setenv("SSH_AUTH_SOCK", sentinel)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    run = subprocess.run

    def git(*args, cwd=work):
        return (
            run(
                ("/usr/bin/git", *args),
                cwd=cwd,
                check=True,
                capture_output=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                },
            )
            .stdout.decode()
            .strip()
        )

    default = "publication/fixture" if scenario == "default" else "main"
    git("init", "-q", "-b", default)
    seed = None
    if scenario == "empty":
        (work / "README.md").write_text("# fixture\n")
        git("add", "README.md")
        git(
            "-c",
            "user.name=EMURU",
            "-c",
            "user.email=emuru@localhost",
            "commit",
            "-qm",
            "Initialize local project",
        )
        seed = {
            "repository": "fixture",
            "commit": git("cat-file", "commit", "HEAD") + "\n",
        }
        git("init", "--bare", "-q", str(remote))
    else:
        (work / "app.py").write_text("before\n")
        (work / ".gitattributes").write_text("app.py filter=untrusted\n")
        git("add", "app.py", ".gitattributes")
        git(
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "baseline",
        )
        git("clone", "-q", "--bare", str(work), str(remote))
    baseline = git("rev-parse", "HEAD")
    git("config", "credential.helper", f"!{sentinel}", cwd=remote)
    existing_head = scenario in {"working-head", "guarded-head", "guarded-head-race"}
    if existing_head:
        git("update-ref", "refs/heads/publication/fixture", baseline, cwd=remote)
    if scenario == "guarded-head-race":
        hook = remote / "hooks/pre-receive"
        hook.write_text("""#!/bin/sh
read -r old new ref
test "$ref" != "$(git symbolic-ref HEAD)"
""")
        hook.chmod(0o700)

    traces = []
    app_secret = "fixture_app_secret"

    def isolated(args, **kwargs):
        env = kwargs["env"] | {"GIT_ALLOW_PROTOCOL": "file"}
        assert sentinel not in repr(env) + repr(args)
        assert app_secret not in repr(env) + repr(args)
        with open(f"/proc/self/fd/{kwargs['pass_fds'][0]}", "rb") as config:
            assert b"extraHeader = Authorization: Basic" in config.read()
        traces.append(args)
        return run(args, **(kwargs | {"env": env}))

    monkeypatch.setattr(subprocess, "run", isolated)

    def endpoint(method, path, *, bearer, body, status):
        assert (
            method == "GET" and bearer == app_secret and body is None and status == 200
        )
        if path == "/repos/Galaxerr/project":
            return {
                "id": 72,
                "owner": {"id": github_app.OWNER_ID},
                "full_name": "Galaxerr/project",
                "default_branch": git("symbolic-ref", "--short", "HEAD", cwd=remote),
            }
        if "/rules/branches/" in path:
            if scenario == "protected" or (existing_head and path.endswith("/main")):
                return [{"type": "update", "ruleset_id": 123}]
            return []
        if "/rulesets/" in path:
            return {
                "id": 123,
                "target": "branch",
                "source_type": "Repository",
                "source": "Galaxerr/project",
                "enforcement": "active",
                "conditions": {
                    "ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}
                },
                "rules": [{"type": "update"}],
                **({"bypass_actors": []} if scenario != "working-head" else {}),
            }
        if "/branches/" in path:
            return {"protected": False, "commit": {"sha": baseline}}
        assert "/activity?" in path
        actor = {"id": github_app.BOT_ID, "login": github_app.BOT}
        timestamp = "2099-01-01T00:00:00Z"
        activity = (
            {"activity_type": "branch_creation", "timestamp": timestamp, "actor": actor}
            if scenario == "existing"
            else {
                "push_type": "normal" if existing_head else "branch_creation",
                "pushed_at": timestamp,
                "pusher": actor,
            }
        )
        return [
            {
                "id": 42,
                "before": baseline if existing_head else ZERO,
                "after": git("rev-parse", "refs/heads/publication/fixture", cwd=remote),
                "ref": "refs/heads/publication/fixture",
                **activity,
            }
        ]

    transport = GitHub("project", 72, request=endpoint)
    transport.url = remote.as_uri()
    monkeypatch.setattr(transport, "token", lambda operation: nullcontext(app_secret))
    publisher = Publisher(state, transport)
    binding = BINDING | {"baseline": baseline, "seed": seed}

    def prepare():
        return publisher.preview(
            binding,
            {"operation": "push", "branch": "publication/fixture"},
            {"app.py": "after\n"},
            "request-1",
        )

    refuses = {
        "empty": "default branch cannot be verified",
        "default": "current default branch is protected",
        "working-head": "verified default-branch ruleset",
    }
    if scenario in refuses:
        with pytest.raises(QualificationError, match=refuses[scenario]):
            prepare()
        assert not any("push" in args for args in traces)
        return
    preview = prepare()
    assert preview["default"] == "main"
    assert preview["expected"] == (baseline if existing_head else ZERO)

    def race(_):
        if scenario == "race":
            git("update-ref", "refs/heads/publication/fixture", baseline, cwd=remote)
        if scenario in {"race", "guarded-head-race"}:
            git("symbolic-ref", "HEAD", "refs/heads/publication/fixture", cwd=remote)

    if scenario == "default-changed":
        git("update-ref", "refs/heads/trunk", baseline, cwd=remote)
        git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=remote)
        with pytest.raises(QualificationError, match="default branch changed"):
            publisher.approve(preview["id"], binding, "request-2", ci_disabled=True)
        assert not any("push" in args for args in traces)
        return
    if scenario == "protected":
        with pytest.raises(QualificationError, match="protected branch"):
            publisher.approve(
                preview["id"],
                binding,
                "request-2",
                ci_disabled=True,
                guard=race,
            )
        assert not any("push" in args for args in traces)
        return
    result = publisher.approve(
        preview["id"],
        binding,
        "request-2",
        ci_disabled=True,
        guard=race,
    )
    if scenario in {"race", "guarded-head-race"}:
        assert result["status"] == "uncertain"
        assert (
            git("rev-parse", "refs/heads/publication/fixture", cwd=remote) == baseline
        )
        assert len([args for args in traces if "push" in args]) == 1
        return
    commit = preview["commit"]
    assert result["receipt"] == {
        "activity": 42,
        "actor": github_app.BOT,
        "commit": commit,
    }
    assert git("rev-parse", "refs/heads/publication/fixture", cwd=remote) == commit
    assert git(
        "show", "-s", "--format=%P%n%an <%ae>%n%cn <%ce>", commit, cwd=remote
    ).splitlines() == [
        baseline,
        f"{github_app.BOT} <{BOT_EMAIL}>",
        f"{github_app.BOT} <{BOT_EMAIL}>",
    ]
    assert git("show", f"{commit}:app.py", cwd=remote) == "after"
    assert len([args for args in traces if "push" in args]) == 1
    assert not os.path.exists(work / sentinel)


def test_unconfirmed_token_revocation_fences_fresh_approval_across_restart(
    setup, monkeypatch
):
    from emuru.projects.github_app import TokenRevocationError

    publisher, endpoint, state = setup
    push = push_preview(publisher)
    expires = time.time() + 100

    def revoke_failed(effect, changes, claim):
        raise TokenRevocationError(expires)

    monkeypatch.setattr(endpoint, "push", revoke_failed)
    with pytest.raises(TokenRevocationError):
        approve(publisher, push)
    restarted = Publisher(state, endpoint)
    with pytest.raises(ValueError, match="credentials are fenced"):
        approve(restarted, push)
    assert endpoint.pushed == 0


@pytest.mark.parametrize("branch", ["main", "Main", "refs/heads/main"])
def test_publisher_refuses_main_without_remote_access(setup, branch):
    publisher, endpoint, _ = setup
    with pytest.raises(ValueError, match="branch"):
        publisher.preview(
            BINDING,
            {"operation": "push", "branch": branch},
            {"app.py": "pass\n"},
            "protected",
        )
    assert endpoint.pushed == 0


def test_reconfigured_publisher_reads_history_without_accessing_the_new_remote(setup):
    publisher, endpoint, state = setup
    preview = push_preview(publisher)
    endpoint.lost = True
    assert approve(publisher, preview)["status"] == "uncertain"
    new_remote = Mock(repository_id=99)
    new_remote.name = "new-project"

    restarted = Publisher(state, new_remote)
    assert restarted.status(preview["id"], 12, 34)["status"] == "uncertain"
    assert approve(restarted, preview)["status"] == "uncertain"
    new_remote.assert_not_called()
    assert new_remote.mock_calls == []
