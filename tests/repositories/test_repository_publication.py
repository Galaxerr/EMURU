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
        "managed",
    ],
)
def test_disposable_git_ref_and_bot_attribution(tmp_path, monkeypatch, scenario):
    import os
    import subprocess
    from contextlib import nullcontext

    from emuru.projects import github_app, publication_owner, ruleset_verifier
    from emuru.projects.coder.coder_intent import selected_head
    from emuru.projects.coder.coder_journal import BaselineChanged, Journal
    from emuru.projects.github_transport import BOT_EMAIL, GitHub
    from emuru.projects.publication_service import dispatch
    from emuru.projects.repository_destination import initialize, managed_ref
    from emuru.projects.scout import snapshot

    work, remote, state = (tmp_path / d for d in ("work", "origin.git", "state"))
    work.mkdir()
    state.mkdir()
    managed = scenario == "managed"
    branch = "publication/fixture"
    ref = f"refs/heads/{branch}"
    if managed:
        managed_root = tmp_path / "emuru-projects/managed-repositories"
        managed_root.mkdir(mode=0o700, parents=True)
        work = initialize(tmp_path, managed_root / "72", "project", "git", "setup")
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
    if managed:
        seed = {
            "repository": "project",
            "commit": git("cat-file", "commit", "HEAD") + "\n",
        }
        git("clone", "-q", "--bare", str(work), str(remote))
    elif scenario == "empty":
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
    protected = False
    default_locked = True
    activity_head = baseline
    admin_bypass = []
    app_bypass = {}
    admin_available = True
    version = "2026-12-06T17:03:34Z"
    admin_reads = []

    def isolated(args, **kwargs):
        if "pass_fds" not in kwargs:
            return run(args, **kwargs)
        env = kwargs["env"] | {"GIT_ALLOW_PROTOCOL": "file"}
        assert sentinel not in repr(env) + repr(args)
        assert app_secret not in repr(env) + repr(args)
        with open(f"/proc/self/fd/{kwargs['pass_fds'][0]}", "rb") as config:
            assert b"extraHeader = Authorization: Basic" in config.read()
        if "push" in args and scenario in {"race", "guarded-head-race"}:
            if scenario == "race":
                git("update-ref", ref, baseline, cwd=remote)
            git("symbolic-ref", "HEAD", ref, cwd=remote)
        traces.append(args)
        return run(args, **(kwargs | {"env": env}))

    monkeypatch.setattr(subprocess, "run", isolated)

    def endpoint(method, path, *, bearer, body=None, status=200):
        assert method == "GET" and body is None and status == 200
        administrative = bearer == "fixture_admin_token"
        assert bearer == app_secret or (managed and administrative)
        if administrative:
            admin_reads.append(path)
            if not admin_available:
                raise github_app.APIStatusError(method, path, 401)
        if path == "/repos/Galaxerr/project":
            return {
                "id": 72,
                "owner": {"id": github_app.OWNER_ID},
                "full_name": "Galaxerr/project",
                "default_branch": git("symbolic-ref", "--short", "HEAD", cwd=remote),
            }
        if "/rules/branches/" in path:
            if (
                scenario == "protected"
                or (protected and not path.endswith("/main"))
                or (
                    (existing_head or managed)
                    and default_locked
                    and path.endswith("/main")
                )
            ):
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
                "updated_at": version,
                **(
                    {"bypass_actors": admin_bypass}
                    if administrative
                    else {"bypass_actors": []}
                    if scenario not in {"working-head", "managed"}
                    else app_bypass
                ),
            }
        if "/branches/" in path:
            return {
                "protected": False,
                "commit": {
                    "sha": git("rev-parse", ref, cwd=remote) if managed else baseline
                },
            }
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
                "before": activity_head
                if managed
                else baseline
                if existing_head
                else ZERO,
                "after": git("rev-parse", "refs/heads/publication/fixture", cwd=remote),
                "ref": "refs/heads/publication/fixture",
                **activity,
            }
        ]

    transport = GitHub("project", 72, request=endpoint)
    transport.url = remote.as_uri()
    monkeypatch.setattr(github_app, "KEY_PARENT", str(tmp_path / "no-verifier"))
    monkeypatch.setattr(transport, "token", lambda operation: nullcontext(app_secret))
    publisher = Publisher(state, transport)
    binding = BINDING | {"baseline": baseline, "seed": seed}

    if managed:

        def verify(request):
            try:
                ruleset_verifier.check(
                    request, "project", 72, "fixture_admin_token", api=endpoint
                )
            except QualificationError:
                return False
            return True

        monkeypatch.setattr(ruleset_verifier, "verify", verify)
        with closing(publisher.connect()) as db:
            db.execute(
                "INSERT INTO creations (name, approval, private, repository_id) VALUES ('project', 'setup', 1, 72)"
            )
        monkeypatch.setattr(transport, "for_repository", Mock(return_value=transport))
        catalogue = tmp_path / "emuru-projects/repository-catalogue.json"
        catalogue.write_text(json.dumps({"project": str(work)}))
        catalogue.chmod(0o600)
        policy = {
            "kind": "repository-policy",
            "repository": "project",
            "request": "setup",
            "owner": 12,
            "bot": 34,
            "issued": 1,
            "expires": binding["policy_expires"],
            "binding": digest(["project", str(work)]),
        }
        records = [policy]
        monkeypatch.setattr(
            publication_owner,
            "transaction",
            lambda *_, **__: nullcontext((records, None)),
        )
        monkeypatch.setattr(
            publication_owner.repository_setup,
            "destination",
            lambda *_: {
                "name": "project",
                "repository_id": 72,
                "approval": "setup",
                "setup_expires": binding["policy_expires"],
            },
        )
        monkeypatch.setattr(
            publication_owner, "call", lambda message: dispatch(publisher, message)
        )

        def preflight():
            return publication_owner.check_branch(tmp_path, "project", 12, 34, branch)

        git("update-ref", ref, baseline, cwd=remote)
        with pytest.raises(QualificationError, match="branch moved"):
            preflight()
        git("update-ref", "-d", ref, cwd=remote)
        admin_reads.clear()
        preflight()
        assert selected_head(tmp_path, policy, branch) == baseline
        preview = publisher.preview(
            binding,
            {"operation": "push", "branch": branch},
            {"README.md": "first\n"},
            "preview-1",
        )
        activity_head = ZERO
        find_push = transport.find_push
        monkeypatch.setattr(transport, "find_push", lambda _: None)
        assert (
            publisher.approve(preview["id"], binding, "approve-1", ci_disabled=True)[
                "status"
            ]
            == "uncertain"
        )
        with pytest.raises(ValueError, match="confirmed first"):
            preflight()
        monkeypatch.setattr(transport, "find_push", find_push)
        publisher = Publisher(state, transport)
        published = publisher.status(preview["id"], 12, 34)
        assert published["status"] == "published"
        first = published["commit"]
        assert not admin_reads

        admin_available = False
        with pytest.raises(QualificationError, match="without bypass actors"):
            preflight()
        admin_available = True
        app_bypass = {"bypass_actors": [{"actor_type": "Integration", "actor_id": 123}]}
        calls = len(admin_reads)
        with pytest.raises(QualificationError, match="without bypass actors"):
            preflight()
        assert len(admin_reads) == calls
        app_bypass = {}

        default_locked = False
        with pytest.raises(QualificationError, match="default-branch ruleset"):
            preflight()
        default_locked = True
        protected = True
        with pytest.raises(QualificationError, match="protected ruleset"):
            preflight()
        protected = False
        assert selected_head(tmp_path, policy, branch) == baseline
        preflight()
        preflight()
        assert selected_head(tmp_path, policy, branch) == first
        assert selected_head(tmp_path, policy, "publication/other") == baseline
        assert (work / "README.md").read_text() == "# project\n"
        stale = {
            "repository": "project",
            "attempt": binding["attempt"],
            "head": baseline,
        }
        records.append(
            {"kind": "repository-intent", "attempt": stale["attempt"], "branch": branch}
        )
        with pytest.raises(BaselineChanged):
            Journal(tmp_path).require_baseline(records, stale)
        Journal(tmp_path).require_baseline(records, stale | {"head": first})
        snapshot_dir = tmp_path / "snapshot"
        snapshot_dir.mkdir()
        snapshot(
            {
                "path": str(work),
                "repository": "project",
                "baseline": first,
                "files": ["README.md"],
                "timeout_seconds": 10,
            },
            snapshot_dir,
            baseline_ref=managed_ref(branch),
        )
        assert (snapshot_dir / "0").read_bytes() == b"first\n"

        second_binding = binding | {
            "baseline": first,
            "seed": None,
            "evidence": "f" * 64,
        }
        second = publisher.preview(
            second_binding,
            {"operation": "push", "branch": branch},
            {"README.md": "second\n"},
            "preview-2",
        )
        activity_head = first
        git("update-ref", ref, baseline, cwd=remote)
        with pytest.raises(QualificationError, match="branch moved"):
            preflight()
        with pytest.raises(QualificationError, match="branch head is stale"):
            publisher.approve(
                second["id"], second_binding, "approve-2", ci_disabled=True
            )
        git("update-ref", ref, first, cwd=remote)

        admin_available = False
        with pytest.raises(QualificationError, match="without bypass actors"):
            publisher.approve(
                second["id"], second_binding, "approve-2", ci_disabled=True
            )
        admin_available = True

        with monkeypatch.context() as patch:

            def delay_owner_confirmation(_):
                patch.setattr(time, "monotonic", lambda: float("inf"))

            with pytest.raises(ValueError, match="ruleset check expired"):
                publisher.approve(
                    second["id"],
                    second_binding,
                    "approve-2",
                    ci_disabled=True,
                    guard=delay_owner_confirmation,
                )
        admin_bypass = [{"actor_type": "Integration", "actor_id": 123}]
        with pytest.raises(QualificationError, match="without bypass actors"):
            publisher.approve(
                second["id"], second_binding, "approve-2", ci_disabled=True
            )
        admin_bypass = []
        version = "2026-12-06T17:03:35Z"
        with pytest.raises(QualificationError, match="ruleset changed since review"):
            publisher.approve(
                second["id"], second_binding, "approve-2", ci_disabled=True
            )
        assert publisher.row(second["id"])[0]["state"] == "preview"
        assert git("rev-parse", ref, cwd=remote) == first
        second = publisher.preview(
            second_binding,
            {"operation": "push", "branch": branch},
            {"README.md": "second\n"},
            "preview-3",
        )
        with pytest.raises(ValueError, match="separate owner approval"):
            publisher.approve(
                second["id"], second_binding, "preview-3", ci_disabled=True
            )
        published = publisher.approve(
            second["id"], second_binding, "approve-3", ci_disabled=True
        )
        assert published["status"] == "published"
        assert selected_head(tmp_path, policy, branch) == first
        records.append({"kind": "repository-revoke", "repository": "project"})
        with pytest.raises(ValueError, match="enrollment is no longer active"):
            preflight()
        records.pop()
        preflight()
        assert selected_head(tmp_path, policy, branch) == published["commit"]
        assert git("show", f"{published['commit']}:README.md") == "second"
        git("update-ref", "-d", ref, cwd=remote)
        with pytest.raises(QualificationError, match="branch moved"):
            preflight()
        with pytest.raises(ValueError, match="last confirmed publication"):
            publisher.preview(
                binding,
                {"operation": "push", "branch": branch},
                {"README.md": "from stale seed\n"},
                "preview-stale",
            )
        assert len([args for args in traces if "push" in args]) == 2
        return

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
            )
        assert not any("push" in args for args in traces)
        return
    result = publisher.approve(
        preview["id"],
        binding,
        "request-2",
        ci_disabled=True,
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
