"""Offline owner admission, journal replay, narrowing, and revocation."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from emuru.projects import board, supervisor, supervisor_controls, supervisor_lifecycle
from emuru.projects.coder import coder_admission as repository_admission
from emuru.projects.coder import coder_authority as authority
from emuru.projects.coder import coder_intent as repository_intent
from emuru.projects.scout import digest
from emuru.telegram.queue import TelegramQueue, load_telegram_settings
from emuru.vault.mutations import begin_request, finish_request, journal

ROOT = Path(__file__).resolve().parents[2]
SCOPE = {
    "operations": ["check", "edit"],
    "read": ["app.py"],
    "write": ["app.py"],
    "create": [],
    "checks": ["unit"],
    "providers": ["approved"],
}
LIMITS = {
    "runs": 1,
    "seconds": 60,
    "model_iterations": 2,
    "checks": 1,
    "output_bytes": 256,
}


@pytest.fixture
def authority_profile(tmp_path):
    projects = tmp_path / "emuru-projects"
    projects.mkdir(mode=0o700)
    supervisor._initialize(tmp_path)
    catalogue = projects / "repository-catalogue.json"
    repository = str(tmp_path / "repo")
    catalogue.write_text(json.dumps({"repo": repository}))
    catalogue.chmod(0o600)
    queue = TelegramQueue(
        tmp_path / "emuru-telegram/queue.sqlite3",
        load_telegram_settings(ROOT / "infra/hermes/telegram-settings.json"),
        42,
    )
    yield tmp_path, queue, digest(["repo", repository])
    queue.close()


def update(queue, uid, text, **extras):
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "date": int(queue.now()),
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False},
            "text": text,
            **extras,
        },
    }


def control(home, queue, uid, payload):
    text = payload["message"]["text"]
    vault = home / "vault"
    assert queue.stage(7, [payload], receive=True) == ["queued"]
    row = queue.claim(7)
    request, _ = begin_request(home, vault, 42, 7, uid, text, fresh=True)
    queue.mark_tools_started(7, uid)
    result = supervisor_controls.owner_control(
        home, vault, ROOT, text, 42, 7, request, uid
    )
    assert supervisor_controls.outcome(home, vault, 42, 7, uid) == result
    finish_request(home, request)
    queue.finish(row["sequence"], True)
    return result


def enroll(queue, binding, *, tasks=1):
    policy = {
        "repository": "repo",
        "binding": binding,
        "scope": SCOPE,
        "per_task": LIMITS,
        "total": {kind: amount * tasks for kind, amount in LIMITS.items()},
        "expires": int(queue.now()) + 600,
    }
    return "/project repository-enroll " + json.dumps(policy)


def test_managed_setup_binds_independent_checkouts_and_respects_revocation(
    authority_profile,
):
    from emuru.projects import github_app, repository_setup

    home, queue, _ = authority_profile
    contracts = {
        "unit": {
            "path": "app.py",
            "function": "total",
            "cases": [{"args": [], "expected": 1}],
        }
    }
    preset = {
        "branch": "emuru/work",
        "scope": SCOPE
        | {"read": ["README.md", "app.py"], "write": [], "create": ["app.py"]},
        "per_task": LIMITS,
        "total": LIMITS,
        "seconds": 300,
    }
    projects = home / "emuru-projects"
    for name, value in [
        ("repository-checks.json", contracts),
        ("repository-setup.json", preset),
    ]:
        path = projects / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    approved = repository_setup.preset(home)
    expires = int(time.time()) + 300

    def complete(name, repository_id, approval):
        return repository_setup.complete(
            home,
            {
                "status": "created",
                "repository": f"{github_app.OWNER}/{name}",
                "repository_id": repository_id,
            },
            {
                "name": name,
                "repository_id": repository_id,
                "setup": approved,
                "setup_expires": expires,
            },
            approval,
            42,
            7,
        )

    for name, repository_id, approval in [
        ("Lantern", 1024, "a" * 32),
        ("Beacon", 2048, "b" * 32),
    ]:
        repository = name.casefold()
        assert complete(name, repository_id, approval) == repository
        assert complete(name, repository_id, approval) == repository
        checkout = projects / "managed-repositories" / str(repository_id)
        assert (checkout / "README.md").read_text() == f"# {repository}\n"
        policy = authority._active(supervisor_lifecycle.snapshot(home), repository)
        assert (
            authority.repository_source(home, repository, policy["binding"]) == checkout
        )

    lantern = authority._active(supervisor_lifecycle.snapshot(home), "lantern")
    revoke = f'/project repository-revoke {{"repository":"lantern","policy":{lantern["generation"]}}}'
    assert "revoked" in control(home, queue, 1, update(queue, 1, revoke))
    with pytest.raises(ValueError, match="revoked"):
        complete("Lantern", 1024, "a" * 32)
    assert complete("Beacon", 2048, "b" * 32) == "beacon"


def test_only_direct_durable_owner_control_can_enroll(authority_profile):
    home, queue, binding = authority_profile
    text = enroll(queue, binding)
    spoofed = [
        {"from": {"id": 43, "is_bot": False}},
        {"forward_origin": {"type": "hidden_user"}},
        {"reply_to_message": {"message_id": 9}},
        {"entities": [{"type": "blockquote", "offset": 0, "length": len(text)}]},
    ]
    assert (
        queue.stage(
            7, [update(queue, i, text, **extras) for i, extras in enumerate(spoofed, 1)]
        )
        == [None] * 4
    )
    assert supervisor_lifecycle.snapshot(home) == []
    assert "catalogue binding" in control(
        home, queue, 5, update(queue, 5, enroll(queue, "f" * 64))
    )
    direct = update(queue, 6, text)
    assert control(home, queue, 6, direct).startswith("Repository policy enrolled")
    assert queue.stage(7, [direct]) == ["completed"]
    assert "already enrolled" in control(home, queue, 7, update(queue, 7, text))
    with pytest.raises(ValueError, match="incompatible"):
        supervisor_lifecycle.check_compatible(home, home)
    supervisor_lifecycle.check_compatible(home, ROOT)


@pytest.mark.parametrize("source", ["current", "conversation"])
def test_standing_repository_admission(authority_profile, monkeypatch, source):
    home, queue, binding = authority_profile
    assert "enrolled" in control(
        home, queue, 1, update(queue, 1, enroll(queue, binding))
    )
    monkeypatch.setenv("EMURU_REPOSITORY_PROVIDER", "approved")
    effects = []

    def head(home, policy, branch=None):
        effects.append(policy["repository"])
        return "a" * 40

    monkeypatch.setattr(repository_intent, "selected_head", head)
    monkeypatch.setattr(board, "repository_card", lambda *_: "t_abcd")
    monkeypatch.setattr(board, "require_repository_card", lambda *_: None)

    final_goal = (
        "Fix total in repo"
        if source == "current"
        else "Fix total on branch docs/named."
    )
    for uid, goal, scope in (
        (2, "Edit private.py in repo", SCOPE | {"read": ["app.py", "private.py"]}),
        (3, "Push repo", SCOPE | {"operations": ["check", "edit", "push"]}),
        (4, final_goal, SCOPE),
    ):
        payload = update(queue, uid, goal)
        assert queue.stage(7, [payload], receive=True) == ["queued"]
        assert queue.claim(7) is None
        receipt = queue.claim_receipt(7)
        queue.finish_receipt(receipt["sequence"], delivered=True)
        row = queue.claim(7)
        vault = home / "vault"
        request, _ = begin_request(home, vault, 42, 7, uid, goal, fresh=True)
        with journal(home) as db:
            db.execute(
                "INSERT INTO active_request VALUES (1,?,?,?,?)",
                (request, str(queue.path), 7, uid),
            )
            db.commit()
        admission = repository_admission.RepositoryAdmission(
            home, vault, goal, 42, 7, request, uid
        )
        if uid == 4:
            monkeypatch.setenv("EMURU_PUBLICATION_REPOSITORY", "repo")
            monkeypatch.delenv("EMURU_PUBLICATION_WORKING_BRANCH", raising=False)
            ambiguous = repository_admission.RepositoryAdmission(
                home, vault, goal, 42, 7, request, uid
            )
            assert ambiguous.resolve([], "current")["status"] == "ambiguous"
            assert ambiguous.choice == "Which enrolled repository should I use? repo."
            if source == "current":
                missing_branch = repository_admission.RepositoryAdmission(
                    home, vault, goal, 42, 7, request, uid
                )
                assert missing_branch.resolve(["repo"], "current") == {
                    "status": "needs_branch",
                    "message": "Which permitted working branch should I use?",
                }
            monkeypatch.setenv("EMURU_PUBLICATION_WORKING_BRANCH", "emuru/work")
        history = ()
        if uid == 4 and source == "conversation":
            earlier = "I want to work in repo."
            history = (
                {
                    "role": "user",
                    "content": earlier,
                    "display_metadata": {
                        repository_admission.PROVENANCE: {
                            "update": 3,
                            "sha256": hashlib.sha256(earlier.encode()).hexdigest(),
                        }
                    },
                },
            )
        admission.bind_history(history, "synthetic-session")
        resolution = source if uid == 4 else "current"
        assert admission.resolve(["repo"], resolution)["status"] == "resolved"
        prepared = admission.prepare(scope)
        deadline = time.monotonic() + 10
        assert admission.commit(ROOT, deadline) == repository_admission.REFUSAL
        assert not effects
        if uid == 4:
            assert prepared["status"] == "prepared"
            branch = "emuru/work" if source == "current" else "docs/named"
            assert admission.acknowledgement() == (
                f"On it, boss! I’ll make the requested change in repo on {branch}"
            )
            assert admission.commit(ROOT, deadline, delivery=123) == ""
            assert (
                admission.commit(ROOT, deadline, delivery=123)
                == repository_admission.REFUSAL
            )
        else:
            assert prepared["status"] == "refused"
        with journal(home) as db:
            db.execute("DELETE FROM active_request")
            db.commit()
        finish_request(home, request)
        queue.finish(row["sequence"], True)
        assert queue.stage(7, [payload], receive=True) == ["completed"]

    assert effects == ["repo"]
    records = supervisor_lifecycle.snapshot(home)
    assert [record["kind"] for record in records] == [
        "repository-policy",
        repository_intent.PREPARED,
        repository_intent.KIND,
    ]
    assert records[-1]["intent"]["update"] == 4
    assert records[-1]["baseline"] == "a" * 40
    assert "confirmation" not in records[-1]

    assert repository_intent.status(home, "4", 42, 7)["outcome"] == "planning"
    with pytest.raises(ValueError, match="No bound"):
        repository_intent.status(home, "4", 42, 8)

    monkeypatch.setattr(repository_intent, "selected_head", lambda *_: "b" * 40)
    monkeypatch.setattr(
        authority, "bound_checks", lambda *_: {"unit": {"path": "app.py"}}
    )
    repository_intent.materialize(home, "approved")
    assert repository_intent.status(home, "4", 42, 7)["outcome"] == "failed"
    assert all(
        record["kind"] != "repository-reservation"
        for record in supervisor_lifecycle.snapshot(home)
    )


def test_reservations_are_narrow_atomic_and_fenced_by_revocation(authority_profile):
    home, queue, binding = authority_profile
    assert "enrolled" in control(
        home, queue, 1, update(queue, 1, enroll(queue, binding))
    )
    args = {
        "repository": "repo",
        "policy": 1,
        "head": "a" * 40,
        "scope": SCOPE,
        "limits": LIMITS,
        "expires": int(queue.now()) + 30,
    }
    for key in SCOPE:
        with pytest.raises(ValueError, match="exceeds active policy"):
            authority.reserve(
                home, **(args | {"scope": SCOPE | {key: ["extra"]}}), attempt="d" * 32
            )
    with pytest.raises(ValueError, match="exceeds active policy"):
        authority.reserve(
            home, **(args | {"expires": int(queue.now()) - 1}), attempt="d" * 32
        )

    def reserve(attempt):
        try:
            return attempt, authority.reserve(home, **args, attempt=attempt)
        except ValueError as error:
            assert "budget exhausted" in str(error)
            return None

    with ThreadPoolExecutor(2) as threads:
        admitted = [r for r in threads.map(reserve, ["b" * 32, "c" * 32]) if r]
    [(attempt, fingerprint)] = admitted
    records = supervisor_lifecycle.snapshot(home)
    assert (
        authority.require_reservation(records, attempt, fingerprint)["head"]
        == args["head"]
    )
    with pytest.raises(ValueError, match="changed"):
        authority.require_reservation(records, attempt, "f" * 64)
    revoke = '/project repository-revoke {"repository":"repo","policy":1}'
    assert "revoked" in control(home, queue, 2, update(queue, 2, revoke))
    records = supervisor_lifecycle.snapshot(home)
    with pytest.raises(ValueError, match="revoked"):
        authority.require_reservation(records, attempt, fingerprint)
    with pytest.raises(ValueError, match="exceeds active policy"):
        authority.reserve(home, **args, attempt="d" * 32)
    assert sum(record["kind"] == "repository-reservation" for record in records) == 1


def test_export_uses_committed_blobs_and_fences_stale_or_revoked_work(
    authority_profile, monkeypatch
):
    import subprocess

    home, queue, binding = authority_profile
    repo, staging = home / "repo", home / "staging"
    repo.mkdir()
    staging.mkdir(mode=0o700)

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                *args,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    git("init", "--quiet")
    (repo / "app.py").write_text("return_value = 1\n")
    (repo / "outside.txt").write_text("unapproved\n")
    git("add", "app.py", "outside.txt")
    git("commit", "--quiet", "-m", "fixture")
    head = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("return_value = 99\n")
    text = enroll(queue, binding, tasks=3)
    assert "enrolled" in control(home, queue, 1, update(queue, 1, text))

    def reserve(attempt, baseline):
        return authority.reserve(
            home,
            repository="repo",
            policy=1,
            attempt=attempt,
            head=baseline,
            scope=SCOPE,
            limits=LIMITS,
            expires=int(queue.now()) + 30,
        )

    stale = "b" * 32
    with pytest.raises(ValueError, match="differs from repository HEAD"):
        authority.export_reservation(home, staging, stale, reserve(stale, "f" * 40))
    assert not list(staging.iterdir())
    attempt = "c" * 32
    fingerprint = reserve(attempt, head)
    output = authority.export_reservation(home, staging, attempt, fingerprint)
    assert {path.name for path in output.iterdir()} == {"0", "manifest.json"}
    assert (output / "0").read_text() == "return_value = 1\n"
    assert (repo / "app.py").read_text() == "return_value = 99\n"
    snapshot = authority.snapshot

    def revoke_during_export(*args, **kwargs):
        snapshot(*args, **kwargs)
        revoke = '/project repository-revoke {"repository":"repo","policy":1}'
        assert "revoked" in control(home, queue, 2, update(queue, 2, revoke))

    monkeypatch.setattr(authority, "snapshot", revoke_during_export)
    interrupted = "d" * 32
    grant = reserve(interrupted, head)
    with pytest.raises(ValueError, match="revoked"):
        authority.export_reservation(home, staging, interrupted, grant)
    assert list(staging.iterdir()) == [output]


def test_repository_status_requires_native_claim_before_executing(
    authority_profile, monkeypatch
):
    from contextlib import contextmanager

    from emuru.projects.coder.coder_journal import KIND, NATIVE_ENGINE

    home, _, _ = authority_profile
    attempt = "a" * 32
    intent = {
        "kind": repository_intent.KIND,
        "attempt": attempt,
        "intent": {"owner": 42, "bot": 7, "update": 4},
    }
    records = [intent | {"kind": repository_intent.PREPARED}, intent]
    native_run = None

    @contextmanager
    def transaction(selected):
        assert selected == home
        yield records, None

    def require_card(selected, submitted, *, claimed=False):
        assert selected == home and submitted == intent and claimed
        if native_run is None:
            raise ValueError("Missing native run")

    monkeypatch.setattr(repository_intent, "transaction", transaction)
    monkeypatch.setattr(board, "require_repository_card", require_card)
    assert repository_intent.status(home, "4", 42, 7)["outcome"] == "planning"
    records.append(
        {"kind": KIND, "attempt": attempt, "phase": "claim", "engine": NATIVE_ENGINE}
    )
    assert (
        repository_intent.status(home, "4", 42, 7)["outcome"]
        == "awaiting claim verification"
    )
    native_run = 1
    assert repository_intent.status(home, "4", 42, 7)["outcome"] == "executing"


@pytest.mark.parametrize("receive", [False, True])
def test_publication_approval_requires_durable_original_message(
    authority_profile, receive
):
    from emuru.projects.publication_owner import confirmed_request
    from emuru.vault.mutations import activate_request

    home, queue, _ = authority_profile
    vault = home / "vault"
    text = f"/project publish-approve {'a' * 64} ci-disabled"
    assert queue.stage(7, [update(queue, 1, text)], receive=receive) == ["queued"]
    row = queue.claim(7)
    request, _ = begin_request(home, vault, 42, 7, 1, text, fresh=True)
    activate_request(home, request, queue.path, 7, 1)
    if receive:
        assert confirmed_request(home, vault, text, 42, 7) == request
        queue.finish(row["sequence"], True)
        with pytest.raises(ValueError, match="claim is invalid"):
            confirmed_request(home, vault, text, 42, 7)
    else:
        with pytest.raises(ValueError, match="original private owner message"):
            confirmed_request(home, vault, text, 42, 7)


def test_revoked_enrollment_refuses_fresh_publication_claim(
    authority_profile, monkeypatch
):
    from contextlib import nullcontext

    from emuru.projects import publication_owner
    from emuru.projects.coder.coder_journal import KIND, NATIVE_ENGINE
    from emuru.vault.mutations import activate_request

    home, queue, binding = authority_profile
    assert "enrolled" in control(
        home, queue, 1, update(queue, 1, enroll(queue, binding))
    )
    revoke = '/project repository-revoke {"repository":"repo","policy":1}'
    assert "revoked" in control(home, queue, 2, update(queue, 2, revoke))
    attempt = "d" * 32
    records = list(supervisor_lifecycle.snapshot(home)) + [
        {
            "kind": "repository-reservation",
            "attempt": attempt,
            "repository": "repo",
            "policy": 1,
            "intent": {"owner": 42, "bot": 7},
        },
        {"kind": KIND, "attempt": attempt, "phase": "claim", "engine": NATIVE_ENGINE},
        {"kind": KIND, "attempt": attempt, "phase": "finished", "outcome": "completed"},
    ]
    monkeypatch.setattr(
        publication_owner, "transaction", lambda home: nullcontext((records, None))
    )
    monkeypatch.setenv("EMURU_PUBLICATION_REPOSITORY", "repo")
    sent = []

    def call(message, **kwargs):
        sent.append(message["kind"])
        assert message["kind"] == "lookup"
        return {"attempt": attempt}

    monkeypatch.setattr(publication_owner, "call", call)
    text = f"/project publish-approve {'a' * 64} ci-disabled"
    vault = home / "vault"
    assert queue.stage(7, [update(queue, 3, text)], receive=True) == ["queued"]
    assert queue.claim(7)
    request, _ = begin_request(home, vault, 42, 7, 3, text, fresh=True)
    activate_request(home, request, queue.path, 7, 3)
    with pytest.raises(ValueError, match="enrollment expired or was revoked"):
        publication_owner.command(home, vault, text, 42, 7)
    assert sent == ["lookup"]


@pytest.mark.parametrize("status", ["running", "blocked", "needs_input"])
def test_repository_dispatch_blocks_unresolved_legacy_claim_after_restart(
    authority_profile,
    status,
):
    import sqlite3

    from emuru.projects.coder.coder_dispatch import cycle

    home, _, _ = authority_profile
    path = home / "emuru-projects/kanban.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE tasks (id, idempotency_key, status, assignee, "
            "claim_lock, current_run_id, worker_pid)"
        )
        db.execute("CREATE TABLE task_runs (task_id, profile, ended_at)")
        db.execute(
            "INSERT INTO tasks VALUES ('legacy', NULL, ?, 'emuru-coder', NULL, NULL, NULL)",
            (status,),
        )
    path.chmod(0o600)
    before = path.read_bytes()
    for _ in range(2):
        with pytest.raises(ValueError, match="Legacy coder claim"):
            cycle(home, ROOT, "approved")
    assert path.read_bytes() == before
