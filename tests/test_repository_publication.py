"""Disposable publisher transport and durable approval tests."""

import json
import sqlite3
import time
from contextlib import closing
from unittest.mock import Mock

import pytest

from emuru.projects import github_app, publication_service
from emuru.projects.github_app import QualificationError
from emuru.projects.github_transport import ZERO
from emuru.projects.repository_publication import Publisher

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
        self.opened = 0
        self.stale = False
        self.lost = False
        self.rejected = False
        self.report_http = True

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

    def verify_locked_head(self, effect):
        if self.stale:
            raise QualificationError(
                "PR head requires active update and deletion restrictions."
            )
        return BASELINE

    def pull_request(self, effect, changes, claim):
        self.verify_locked_head(effect)
        self.require_no_pr(effect)
        claim()
        if self.rejected:
            if self.report_http:
                github_app.api("POST", "/repos/Galaxerr/project/pulls", status=201)
            raise QualificationError("Fixture PR rejected.")
        self.opened += 1
        if self.lost:
            raise OSError("response lost")
        return self.find_pr(effect)

    def require_no_pr(self, effect):
        if self.opened:
            raise QualificationError("Fixture PR already exists.")

    def find_pr(self, effect):
        return (
            {"id": 234, "number": 5, "actor": "emuru-bot[bot]"} if self.opened else None
        )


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
        head_locked=preview["operation"] == "pr",
    )


def test_push_and_pr_require_separate_approvals_and_reconcile_after_restart(setup):
    publisher, endpoint, state = setup
    push = push_preview(publisher)
    assert push["commit"] == COMMIT
    endpoint.lost = True
    assert approve(publisher, push)["status"] == "uncertain"
    assert endpoint.pushed == 1

    restarted = Publisher(state, endpoint)
    assert restarted.status(push["id"], 12, 34)["status"] == "published"
    assert approve(restarted, push)["status"] == "published"
    assert endpoint.pushed == 1

    pr = restarted.preview(
        BINDING,
        {
            "operation": "pr",
            "push": push["id"],
            "base": "main",
            "title": "Reviewed",
            "body": "Exact\ntext",
        },
        {},
        "request-3",
    )
    assert endpoint.opened == 0
    with pytest.raises(ValueError):
        approve(restarted, pr, "request-3")
    assert approve(restarted, pr, "request-4")["status"] == "uncertain"
    assert Publisher(state, endpoint).status(pr["id"], 12, 34)["receipt"]["number"] == 5
    assert endpoint.opened == 1


@pytest.mark.parametrize(
    "failure", [None, "persistence", "body_interruption", "diagnostic_interruption"]
)
def test_private_pr_diagnostics_preserve_claim_fencing(
    setup, monkeypatch, caplog, failure
):
    publisher, endpoint, state = setup
    push = push_preview(publisher)
    approve(publisher, push)
    preview = publisher.preview(
        BINDING,
        {
            "operation": "pr",
            "push": push["id"],
            "base": "main",
            "title": "Reviewed",
            "body": "Exact",
        },
        {},
        "request-3",
    )
    endpoint.rejected = True
    message = "GitHub cannot resolve these two branches."
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 422
    response.getheader.return_value = "ABCD:12FF"
    response.read.return_value = json.dumps(
        {"errors": [{"resource": "PullRequest", "code": "custom", "message": message}]}
    ).encode()
    monkeypatch.setattr(
        github_app.http.client, "HTTPSConnection", Mock(return_value=connection)
    )
    if failure == "persistence":
        with publisher.connect_diagnostics() as db:
            db.execute("""
                CREATE TRIGGER reject_diagnostic BEFORE INSERT ON private_pr_diagnostics
                BEGIN SELECT RAISE(ABORT, 'diagnostic insert failed'); END
                """)
    if failure == "body_interruption":
        response.read.side_effect = KeyboardInterrupt
    elif failure == "diagnostic_interruption":
        monkeypatch.setattr(
            publisher, "record_pr_diagnostic", Mock(side_effect=KeyboardInterrupt)
        )
    if failure in {"body_interruption", "diagnostic_interruption"}:
        with pytest.raises(KeyboardInterrupt):
            approve(publisher, preview, "request-4")
    else:
        approve(publisher, preview, "request-4")
    restarted = Publisher(state, endpoint)
    result = restarted.status(preview["id"], 12, 34)
    assert result["status"] == "uncertain"
    assert result["http"]["status"] == 422
    assert result["http"]["request_id"] == "ABCD:12FF"
    assert message not in json.dumps(result)
    assert message not in caplog.text
    assert "diagnostic insert failed" not in caplog.text
    with closing(restarted.connect()) as db:
        row, _ = restarted.row(preview["id"], db)
        assert row["approval_request"] == "request-4"
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='private_pr_diagnostics'"
        ).fetchone()
    with restarted.connect_diagnostics() as db:
        rows = db.execute("SELECT messages FROM private_pr_diagnostics").fetchall()
    assert [json.loads(r[0]) for r in rows] == (
        [] if failure else [[{"error_index": 0, "message": message}]]
    )
    assert approve(restarted, preview, "request-5")["status"] == "uncertain"
    assert connection.getresponse.call_count == 1


def test_private_pr_diagnostics_are_bounded_and_expire_on_restart(setup):
    from emuru.projects.repository_publication import (
        MAX_PR_DIAGNOSTICS,
        PR_DIAGNOSTIC_TTL,
    )

    publisher, endpoint, state = setup
    now = int(time.time())
    publisher.clock = lambda: now
    for index in range(MAX_PR_DIAGNOSTICS + 1):
        publisher.record_pr_diagnostic(
            str(index), [{"error_index": 0, "message": "fixture"}]
        )
    with publisher.connect_diagnostics() as db:
        rows = db.execute("SELECT preview FROM private_pr_diagnostics").fetchall()
    assert len(rows) == MAX_PR_DIAGNOSTICS
    assert "0" not in {row[0] for row in rows}
    restarted = Publisher(state, endpoint, clock=lambda: now + PR_DIAGNOSTIC_TTL)
    with restarted.connect_diagnostics() as db:
        assert (
            db.execute("SELECT count(*) FROM private_pr_diagnostics").fetchone()[0] == 0
        )


def test_idle_publisher_prunes_private_diagnostics(monkeypatch):
    connection = object()
    listener = Mock()
    publisher = Mock()
    listener.accept.side_effect = [TimeoutError, (connection, None)]
    monotonic = Mock(side_effect=[0, 0, 60])
    monkeypatch.setattr(publication_service.time, "monotonic", monotonic)
    assert (
        next(publication_service.accept_connections(listener, publisher)) is connection
    )
    listener.settimeout.assert_called_once_with(60)
    publisher.prune_pr_diagnostics.assert_called_once_with()


@pytest.mark.parametrize("report_http", [True, False])
def test_pr_recovery_keeps_original_claim_and_requires_fresh_approval(
    setup, report_http, monkeypatch
):
    publisher, endpoint, state = setup
    push = push_preview(publisher)
    approve(publisher, push)
    target = {
        "operation": "pr",
        "push": push["id"],
        "base": "main",
        "title": "Reviewed",
        "body": "Exact\ntext",
    }
    original = publisher.preview(BINDING, target, {}, "request-3")
    endpoint.rejected = True
    endpoint.report_http = report_http
    diagnostic = {
        "message": "Validation Failed",
        "errors": [
            {
                "resource": "PullRequest",
                "field": "head",
                "code": "invalid",
                "message": "[redacted]",
            }
        ],
        "documentation_url": "https://docs.github.com/rest/pulls/pulls#create-a-pull-request",
    }
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 422
    response.getheader.return_value = "ABCD:12FF"
    reflected = {"errors": [diagnostic["errors"][0] | {"message": "reflected secret"}]}
    response.read.return_value = json.dumps(diagnostic | reflected).encode()
    receipts_at_close = []

    def read_receipt_before_close():
        with closing(sqlite3.connect(publisher.path)) as db:
            receipts_at_close.extend(
                db.execute(
                    """
                    SELECT status, request_id, error FROM http_receipts
                    JOIN http_receipt_errors USING (preview) WHERE preview=?
                    """,
                    (original["id"],),
                )
            )

    connection.close.side_effect = read_receipt_before_close
    monkeypatch.setattr(
        github_app.http.client, "HTTPSConnection", Mock(return_value=connection)
    )
    assert approve(publisher, original, "request-4")["status"] == "uncertain"
    assert connection.close.call_count == int(report_http)
    assert [
        (status, request_id, json.loads(error))
        for status, request_id, error in receipts_at_close
    ] == ([(422, "ABCD:12FF", diagnostic)] if report_http else [])
    restarted = Publisher(state, endpoint, clock=lambda: original["issued"] + 601)
    assert restarted.status(original["id"], 12, 34)["http"] == (
        {
            "operation": "PR creation",
            "status": 422,
            "request_id": "ABCD:12FF",
            "error": diagnostic,
        }
        if report_http
        else None
    )
    recover = target | {"recovery_of": original["id"]}
    if not report_http:
        with pytest.raises(ValueError, match="eligible HTTP outcome"):
            restarted.preview(BINDING, recover, {}, "request-5")
        # A journal from before HTTP receipts has no pending receipt row.
        with closing(sqlite3.connect(restarted.path)) as db, db:
            db.execute("DELETE FROM http_receipts WHERE preview=?", (original["id"],))
    with pytest.raises(ValueError, match="unchanged"):
        restarted.preview(BINDING, recover | {"title": "Changed"}, {}, "request-5")
    endpoint.opened = 1
    with pytest.raises(QualificationError, match="already exists"):
        restarted.preview(BINDING, recover, {}, "request-5")
    endpoint.opened = 0
    successor = restarted.preview(BINDING, recover, {}, "request-5")
    assert successor["id"] != original["id"]
    assert approve(restarted, original, "request-6")["status"] == "uncertain"
    with pytest.raises(ValueError, match="already claimed"):
        approve(restarted, successor, "request-4")
    endpoint.rejected = False
    assert approve(restarted, successor, "request-6")["status"] == "published"
    assert endpoint.opened == 1
    result = restarted.status(original["id"], 12, 34)
    assert result["status"] == "uncertain"
    assert result["receipt"] is None
    assert result["recovery_claim"] == successor["id"]


@pytest.mark.parametrize("status", [422, 500])
def test_pr_recovery_chain_stops_after_three_consumed_approvals(
    setup, monkeypatch, status
):
    publisher, endpoint, _ = setup
    now = int(time.time())
    publisher.clock = lambda: now
    push = push_preview(publisher)
    approve(publisher, push)
    target = {
        "operation": "pr",
        "push": push["id"],
        "base": "main",
        "title": "Reviewed",
        "body": "Exact",
    }
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = status
    response.getheader.return_value = "ABCD:12FF"
    response.read.return_value = b"{}"
    monkeypatch.setattr(
        github_app.http.client, "HTTPSConnection", Mock(return_value=connection)
    )
    endpoint.rejected = True
    root = publisher.preview(BINDING, target, {}, "original-preview")
    assert approve(publisher, root, "original-approval")["http"]["status"] == status

    now += 601
    first_target = target | {"recovery_of": root["id"]}
    first = publisher.preview(BINDING, first_target, {}, "first-preview")
    sibling = publisher.preview(BINDING, first_target, {}, "sibling-preview")
    assert approve(publisher, first, "first-approval")["http"]["status"] == status
    with pytest.raises(ValueError, match="already consumed"):
        approve(publisher, sibling, "sibling-approval")

    now += 601
    second_target = target | {"recovery_of": first["id"]}
    endpoint.opened = 1
    with pytest.raises(QualificationError, match="already exists"):
        publisher.preview(BINDING, second_target, {}, "second-preview")
    endpoint.opened = 0
    second = publisher.preview(BINDING, second_target, {}, "second-preview")
    with pytest.raises(ValueError, match="already claimed"):
        approve(publisher, second, "first-approval")
    assert approve(publisher, second, "second-approval")["http"]["status"] == status
    assert publisher.status(root["id"], 12, 34)["recovery_claim"] == first["id"]
    assert publisher.status(first["id"], 12, 34)["recovery_claim"] == second["id"]

    now += 601
    with pytest.raises(ValueError, match="attempt limit"):
        publisher.preview(
            BINDING, target | {"recovery_of": second["id"]}, {}, "third-preview"
        )
    assert connection.request.call_count == 3


@pytest.mark.parametrize("found_at", ["head", "commit"])
def test_recovery_refuses_prs_retargeted_to_another_base(monkeypatch, found_at):
    from contextlib import nullcontext
    from urllib.parse import parse_qs, urlparse

    from emuru.projects.github_transport import GitHub

    transport = GitHub("project", 72)
    monkeypatch.setattr(transport, "token", lambda _: nullcontext("fixture"))

    def read(_, path):
        if path.startswith("/pulls?"):
            assert parse_qs(urlparse(path).query) == {
                "state": ["all"],
                "head": ["Galaxerr:qualification"],
            }
            return [{"base": {"ref": "retargeted"}}] if found_at == "head" else []
        assert path == f"/commits/{COMMIT}/pulls"
        return [{"base": {"ref": "retargeted"}}]

    monkeypatch.setattr(transport, "call", read)
    with pytest.raises(QualificationError, match="show no PR"):
        transport.require_no_pr(
            {"branch": "qualification", "base": "main", "commit": COMMIT}
        )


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
            head_locked=False,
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


@pytest.mark.parametrize("scenario", ["existing", "empty", "protected", "race"])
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

    git("init", "-q", "-b", "main")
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
        if "/rules/branches/" in path:
            return [{"type": "update"}] if scenario == "protected" else []
        assert "/activity?" in path
        actor = {"id": github_app.BOT_ID, "login": github_app.BOT}
        timestamp = "2099-01-01T00:00:00Z"
        activity = (
            {"activity_type": "branch_creation", "timestamp": timestamp, "actor": actor}
            if scenario == "existing"
            else {
                "push_type": "branch_creation",
                "pushed_at": timestamp,
                "pusher": actor,
            }
        )
        return [
            {
                "id": 42,
                "before": ZERO,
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
    preview = publisher.preview(
        binding,
        {"operation": "push", "branch": "publication/fixture"},
        {"app.py": "after\n"},
        "request-1",
    )
    assert git("for-each-ref", "--format=%(refname)", cwd=remote) == (
        "" if scenario == "empty" else "refs/heads/main"
    )

    def race(_):
        if scenario == "race":
            git("update-ref", "refs/heads/publication/fixture", baseline, cwd=remote)

    if scenario == "protected":
        with pytest.raises(QualificationError, match="protected branch"):
            publisher.approve(
                preview["id"],
                binding,
                "request-2",
                ci_disabled=True,
                head_locked=False,
                guard=race,
            )
        assert not any("push" in args for args in traces)
        return
    result = publisher.approve(
        preview["id"],
        binding,
        "request-2",
        ci_disabled=True,
        head_locked=False,
        guard=race,
    )
    if scenario == "race":
        assert result["status"] == "uncertain"
        assert (
            git("rev-parse", "refs/heads/publication/fixture", cwd=remote) == baseline
        )
        assert len([args for args in traces if "push" in args]) == 1
        return
    assert result["receipt"] == {"activity": 42, "actor": github_app.BOT}
    commit = preview["commit"]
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


@pytest.mark.parametrize(
    "defect", ["unlocked", "allow-fetch", "stale", "lost", "actor"]
)
def test_pr_transport_requires_locked_exact_head_and_reconciles_exact_actor(
    monkeypatch, defect
):
    from contextlib import nullcontext
    from datetime import UTC, datetime
    from urllib.parse import parse_qs, urlsplit

    from emuru.projects import github_app, github_transport

    payload = {
        "head": "publication/fixture",
        "base": "main",
        "title": "Reviewed fix",
        "body": "exact\nbody",
    }
    row = {
        "id": 100,
        "number": 1,
        "head": {"ref": payload["head"], "sha": COMMIT, "repo": {"id": 72}},
        "base": {"ref": payload["base"], "repo": {"id": 72}},
        "title": payload["title"],
        "body": payload["body"],
        "user": {"id": github_app.BOT_ID, "login": github_app.BOT},
        "created_at": datetime.now(UTC).isoformat(),
    }
    accepted = False
    token_scopes = []

    def endpoint(method, path, *, bearer, body, status):
        nonlocal accepted
        if "/rules/branches/" in path:
            assert bearer == "read"
            if defect == "unlocked":
                return [{"type": "deletion"}]
            return [
                {
                    "type": "update",
                    "parameters": {
                        "update_allows_fetch_and_merge": defect == "allow-fetch"
                    },
                },
                {"type": "deletion"},
            ]
        if method == "GET":
            params = parse_qs(urlsplit(path).query)
            assert params == {
                "state": ["all"],
                "head": ["Galaxerr:publication/fixture"],
                "base": ["main"],
            }
            return [row] if accepted else []
        assert path == "/repos/Galaxerr/project/pulls" and method == "POST"
        assert bearer == "pr" and status == 201 and body == payload
        accepted = True
        if defect == "lost":
            raise OSError("disposable response lost")
        if defect == "actor":
            row["user"]["id"] = 99
        return row

    remote = github_transport.GitHub("project", 72, request=endpoint)
    monkeypatch.setattr(github_transport, "isolated_git", lambda *_: nullcontext(None))

    def token(operation):
        token_scopes.append(operation)
        return nullcontext(operation)

    monkeypatch.setattr(remote, "token", token)
    monkeypatch.setattr(
        remote,
        "head",
        lambda _, branch: BASELINE if branch == "main" or defect == "stale" else COMMIT,
    )
    effect = {
        "branch": payload["head"],
        "base": payload["base"],
        "title": payload["title"],
        "body": payload["body"],
        "commit": COMMIT,
        "issued": int(time.time()),
    }
    claimed = []

    def claim():
        assert not claimed
        claimed.append(True)

    with pytest.raises((QualificationError, OSError)):
        remote.pull_request(effect, {}, claim)
    assert accepted == (defect in {"lost", "actor"})
    assert bool(claimed) == accepted
    if accepted:
        assert remote.find_pr(effect) == (
            {
                "number": 1,
                "id": 100,
                "actor": github_app.BOT,
                "url": "https://github.com/Galaxerr/project/pull/1",
                "sha": COMMIT,
            }
            if defect == "lost"
            else None
        )
        assert token_scopes[-1] == "pr-read"
