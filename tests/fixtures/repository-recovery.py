"""Kill the actual owner dispatcher around durable and native effect boundaries."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path("/opt/emuru")
sys.path.insert(0, str(ROOT / "src"))

from emuru.hermes.profile import installed_runtime
from emuru.projects import board, supervisor
from emuru.projects import supervisor_lifecycle as lifecycle
from emuru.projects.coder import coder_authority as authority
from emuru.projects.coder import coder_dispatch as dispatch
from emuru.projects.coder import coder_intent as intake
from emuru.projects.coder.coder_journal import history
from emuru.projects.scout import digest
from emuru.telegram.queue import TelegramQueue, load_telegram_settings
from emuru.vault.mutations import begin_request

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
    "model_iterations": 6,
    "checks": 1,
    "output_bytes": 65536,
}
CHECK = {"path": "app.py", "function": "total", "cases": [{"args": [], "expected": 2}]}
BASE = "def total():\n    return 1\n"
EDIT = "def total():\n    return 2\n"


def git(repo, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "user.name=Fixture",
                *args,
            ],
            stderr=subprocess.DEVNULL,
        )
        .decode()
        .strip()
    )


def seed(home, *, limits=LIMITS):
    folder, repo = home / "emuru-projects", home / "repo"
    for path in (folder, repo):
        path.mkdir()
    supervisor._initialize(home)
    git(repo, "init", "-q")
    (repo / "app.py").write_text(BASE)
    git(repo, "add", "app.py")
    git(repo, "commit", "-qm", "Original baseline")
    (folder / "repository-catalogue.json").write_text(json.dumps({"repo": str(repo)}))
    (folder / "repository-checks.json").write_text(json.dumps({"unit": CHECK}))
    authority._commit(
        home,
        {
            "kind": "repository-policy",
            "repository": "repo",
            "binding": digest(["repo", str(repo)]),
            "owner": 42,
            "bot": 7,
            "request": "a" * 32,
            "text_hash": "a" * 64,
            "scope": SCOPE,
            "per_task": limits,
            "total": {key: 2 * limit for key, limit in limits.items()},
            "expires": int(time.time()) + 90,
        },
    )
    request, _ = begin_request(home, home / "vault", 42, 7, 2, "Fix total.", fresh=True)
    return {
        "kind": intake.KIND,
        "attempt": hashlib.sha256(("repository:" + request).encode()).hexdigest()[:32],
        "repository": "repo",
        "scope": SCOPE,
        "policy": 1,
        "native_session": "recovery-fixture",
        "intent": {
            "owner": 42,
            "bot": 7,
            "request": request,
            "update": 2,
            "goal": "Fix total.",
        },
    }


def admit(home, intent):
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        intake._admit(home, ROOT, records, size, dict(intent))


def kill():
    os.kill(os.getpid(), signal.SIGKILL)


def killed(operation):
    pid = os.fork()
    if pid == 0:
        try:
            operation()
        except Exception:  # noqa: BLE001 -- child diagnostics precede an independent exit assertion
            import traceback

            traceback.print_exc()
        os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL, status


@contextmanager
def complete(home, body, provider, deadline, *, accepted=True):
    assert provider == "approved" and time.monotonic() < deadline
    message = {"role": "assistant", "content": "done"}
    reason = "stop"
    if body.get("tools"):
        count = sum(msg["role"] == "tool" for msg in body["messages"])
        if count < 3:
            tool, args = (
                ("read_file", {"path": "app.py"}),
                ("write_file", {"path": "app.py", "content": EDIT}),
                (dispatch.CHECK_TOOL, {"name": "unit"}),
            )[count]
            reason = "tool_calls"
            message.update(
                content=None,
                tool_calls=[
                    {
                        "type": "function",
                        "id": f"call-{count}",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }
                ],
            )
        effect = "edit"
    else:
        proposal = json.loads(body["messages"][-1]["content"])["proposal"]
        assert proposal["checks"]["unit"]["exit"] == 0
        message["content"] = json.dumps(
            {
                "accepted": accepted,
                "reason": "Checked.",
                "candidate": proposal["candidate"],
            }
        )
        effect = "review"
    with (home / "effects").open("a") as log:
        log.write(effect + "\n")
    yield lambda: {
        "id": "fixture",
        "object": "chat.completion",
        "model": "emuru",
        "created": 0,
        "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def cycle(home, *, accepted=True):
    return dispatch.cycle(
        home,
        ROOT,
        "approved",
        complete=lambda *args: complete(home, *args, accepted=accepted),
    )


def restrict(home, intent, action):
    if action == "hold":
        lifecycle.fence(home)
        return
    if action == "stop":
        with closing(
            TelegramQueue(
                home / "emuru-telegram/queue.sqlite3",
                load_telegram_settings(ROOT / "infra/hermes/telegram-settings.json"),
                42,
            )
        ) as queue:
            text = "/stop"
            update = {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "date": int(queue.now()),
                    "text": text,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "is_bot": False},
                },
            }
            assert queue.stage(7, [update]) == ["queued"]
            assert queue.claim(7)["update_id"] == 3
            request, _ = begin_request(home, home / "vault", 42, 7, 3, text, fresh=True)
            assert authority.owner_stop(home, home / "vault", text, 42, 7, request, 3)
        return
    fields = {"attempt": intent["attempt"]} if action == "cancel" else {"policy": 1}
    authority._commit(
        home,
        {
            "kind": f"repository-{action}",
            "repository": "repo",
            "owner": 42,
            "bot": 7,
            "request": "b" * 32,
            "text_hash": "b" * 64,
            **fields,
        },
    )


def crash_append(checkpoint, operation, *, after):
    original = supervisor._append

    def append(folder, records, size, value, **kwargs):
        selected = value.get("phase", value["kind"]) == checkpoint
        if selected and not after:
            kill()
        result = original(folder, records, size, value, **kwargs)
        if selected:
            kill()
        return result

    with patch.object(supervisor, "_append", append):
        operation()


def crash_board(function, operation, *, after):
    original = getattr(board, function)

    def run(*args, **kwargs):
        if not after:
            kill()
        original(*args, **kwargs)
        kill()

    with patch.object(board, function, run):
        operation()


def verify_terminal(home, intent, outcome, checks, reviews):
    attempt = intent["attempt"]
    report = intake.status(home, attempt, 42, 7)
    assert report["outcome"] == outcome, report
    assert len(report.get("check_history", ())) == checks, report
    assert len(report.get("review_history", ())) == reviews, report
    records = lifecycle.snapshot(home)
    assert sum(r["kind"] == intake.PREPARED for r in records) == 1
    assert sum(r["kind"] == intake.KIND for r in records) == 1
    assert sum(r["kind"] == "repository-reservation" for r in records) == 1
    facts = history(records, attempt)
    assert sum(r["phase"] == "claim" for r in facts) == 1
    assert sum(r["phase"] == "finished" for r in facts) == 1
    bound = next(r for r in records if r["kind"] == intake.KIND)
    assert board.repository_run(home, ROOT, bound)[0] == (
        "done" if outcome == "completed" else "blocked"
    )
    effects = home / "effects"
    before = effects.read_bytes() if effects.exists() else b""
    assert not cycle(home)
    assert (effects.read_bytes() if effects.exists() else b"") == before
    assert lifecycle.snapshot(home) == records
    with lifecycle.sleeping(home, ROOT):
        assert lifecycle.fenced(lifecycle.snapshot(home))
    return report


def matrix(home, case):
    intent = seed(home)
    if case == "receipt-before-marker":

        def crash():
            with patch.object(supervisor, "_publish_marker", lambda *_: kill()):
                admit(home, intent)

        killed(crash)
    elif case in {"before-admission", "after-admission", "after-card"}:
        checkpoint = intake.KIND if case == "after-card" else intake.PREPARED
        killed(
            lambda: crash_append(
                checkpoint, lambda: admit(home, intent), after=case == "after-admission"
            )
        )
        if case == "before-admission":
            assert not cycle(home)
            admit(home, intent)
    else:
        admit(home, intent)
        if case in {"before-claim", "after-claim"}:
            killed(
                lambda: crash_board(
                    "claim_repository_card",
                    lambda: cycle(home),
                    after=case == "after-claim",
                )
            )
        elif case == "after-unblock":

            def crash():
                with patch.object(
                    board.native_api(ROOT),
                    "claim_task",
                    lambda *_args, **_kwargs: kill(),
                ):
                    cycle(home)

            killed(crash)
        elif case in {"before-check", "before-review"}:
            target, name = (
                (dispatch, "verify")
                if case == "before-check"
                else (dispatch.Attempt, "review")
            )

            def crash():
                with patch.object(target, name, lambda *_: kill()):
                    cycle(home)

            killed(crash)
        elif case == "after-check":
            killed(
                lambda: crash_append("native-observed", lambda: cycle(home), after=True)
            )
        elif case == "after-review":
            killed(
                lambda: crash_append(
                    "native-verified", lambda: cycle(home), after=False
                )
            )
        elif case == "verified":
            killed(
                lambda: crash_append("native-verified", lambda: cycle(home), after=True)
            )
        elif case == "board-done":
            killed(
                lambda: crash_board(
                    "finish_repository_card", lambda: cycle(home), after=True
                )
            )
            restrict(home, intent, "revoke")
        elif case == "finished":
            killed(lambda: crash_append("finished", lambda: cycle(home), after=True))
        elif case == "legacy-finished":

            def finish_legacy(journal, root, bound, fingerprint):
                from emuru.projects.coder.coder_journal import transaction

                attempt = bound["attempt"]
                with transaction(home, write=True) as (records, append):
                    evidence = history(records, attempt)[-1]["output"]
                    append(
                        attempt,
                        fingerprint,
                        "finished",
                        outcome="completed",
                        evidence=evidence,
                    )
                kill()

            def crash():
                with patch.object(dispatch.Journal, "reconcile", finish_legacy):
                    cycle(home)

            killed(crash)
    cycle(home)
    expected = {
        "after-claim": ("interrupted", 0, 0),
        "before-check": ("interrupted", 0, 0),
        "after-check": ("interrupted", 1, 0),
        "before-review": ("interrupted", 1, 0),
        "after-review": ("interrupted", 1, 1),
    }.get(case, ("completed", 1, 1))
    report = verify_terminal(home, intent, *expected)
    if case in {"verified", "board-done", "finished"}:
        assert (home / "effects").read_text().splitlines().count("review") == 1
        if case == "board-done":
            killed(lambda: (intake.claim_notice(home, 42, 7), kill()))
            assert intake.claim_notice(home, 42, 7) is None
            assert intake.notice_state(home, intent["attempt"]) == "uncertain"
        else:
            notice = intake.claim_notice(home, 42, 7)
            assert notice[1]["patch"] == report["patch"]
            assert intake.claim_notice(home, 42, 7) is None
        assert intake.status(home, "2", 42, 7)["patch"] == report["patch"]


def legacy_card(home):
    from hermes_state import SessionDB

    from emuru.projects.coder.coder_admission import PREPARE, PROVENANCE

    intent = seed(home)
    goal = intent["intent"]["goal"]
    route, session = "telegram:fixture:42", "legacy-session"
    queue = TelegramQueue(
        home / "emuru-telegram/queue.sqlite3",
        load_telegram_settings(ROOT / "infra/hermes/telegram-settings.json"),
        42,
    )
    update = {
        "update_id": 2,
        "message": {
            "message_id": 2,
            "date": int(queue.now()),
            "text": goal,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False},
        },
    }
    assert queue.stage(7, [update], receive=True) == ["queued"]
    receipt = queue.claim_receipt(7)
    queue.finish_receipt(receipt["sequence"], delivered=True)
    claim = queue.claim(7, session_key=route)
    queue.mark_interrupted(claim["sequence"])
    assert queue.stage(7, [update], receive=True) == ["interrupted"]
    queue.close()
    db = SessionDB(home / "state.db")
    db.create_session(session, "telegram", session_key=route)
    context = "In repo, total must return two."
    db.append_message(
        session,
        "user",
        context,
        display_metadata={
            PROVENANCE: {
                "update": 1,
                "sha256": hashlib.sha256(context.encode()).hexdigest(),
            },
        },
    )
    db.append_message(
        session,
        "user",
        goal,
        display_metadata={
            PROVENANCE: {
                "update": 2,
                "sha256": hashlib.sha256(goal.encode()).hexdigest(),
            },
        },
    )
    db.append_message(
        session,
        "assistant",
        tool_calls=[
            {
                "id": "prepare",
                "type": "function",
                "function": {"name": PREPARE, "arguments": json.dumps(SCOPE)},
            }
        ],
    )
    db.close()
    repo = home / "repo"
    original = git(repo, "rev-parse", "HEAD")
    bound = dict(intent, baseline=original, context=context)
    task = board.repository_card(home, ROOT, bound)
    before = lifecycle.snapshot(home)
    assert not cycle(home)
    assert not cycle(home)
    assert lifecycle.snapshot(home) == before
    assert intake.status(home, "2", 42, 7)["outcome"] == "interrupted"
    try:
        admit(home, bound)
    except ValueError as error:
        assert "historical card" in str(error)
    else:
        raise AssertionError("Historical request admitted again")
    with board.project_board_readonly(home, ROOT) as (kb, db):
        cards = kb.list_tasks(db, include_archived=True)
        assert [card.id for card in cards] == [task]
        assert cards[0].status == "blocked" and not kb.list_runs(db, task)
    request, _ = begin_request(home, home / "vault", 42, 7, 3, goal, fresh=True)
    fresh = intent | {
        "attempt": hashlib.sha256(("repository:" + request).encode()).hexdigest()[:32],
        "intent": intent["intent"] | {"request": request, "update": 3},
    }
    admit(home, fresh)
    assert cycle(home)
    assert intake.status(home, "3", 42, 7)["outcome"] == "completed"


def legacy_admission(home, reserved):
    from emuru.projects.coder.coder_journal import Journal

    intent = seed(home)
    head = git(home / "repo", "rev-parse", "HEAD")
    intent["baseline"] = head
    intent["task"] = board.repository_card(home, ROOT, intent)
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        supervisor._append(home / "emuru-projects/supervisor", records, size, intent)
    if reserved:
        authority.reserve(
            home,
            repository="repo",
            policy=1,
            attempt=intent["attempt"],
            head=head,
            scope=SCOPE,
            limits=LIMITS,
            expires=int(time.time()) + 20,
            intent=intent["intent"],
        )
    before = lifecycle.snapshot(home)
    assert not cycle(home)
    assert not cycle(home)
    assert Journal(home).queued() is None
    assert lifecycle.snapshot(home) == before
    assert "Historical admission" in intake.status(home, "2", 42, 7)["reason"]
    assert not (home / "effects").exists()


def legacy_claim(home, resolved):
    from emuru.projects.coder import coder_journal as receipts

    intent = seed(home)
    admit(home, intent)
    intake.materialize(home, "approved")
    attempt = intent["attempt"]
    journal = receipts.Journal(home)
    fingerprint = journal.binding(attempt)
    # Seed historical bytes through the journal validator.
    with (
        patch.object(receipts, "require_native_write"),
        receipts.transaction(home, write=True) as (_, append),
    ):
        append(attempt, fingerprint, "claim", engine="legacy-worker")
        if resolved:
            evidence = journal.store_evidence(attempt, {"reason": "Worker stopped."})
            append(
                attempt,
                fingerprint,
                "finished",
                outcome="interrupted",
                evidence=evidence,
            )
    request, _ = begin_request(home, home / "vault", 42, 7, 3, "Fix total.", fresh=True)
    fresh = intent | {
        "attempt": hashlib.sha256(("repository:" + request).encode()).hexdigest()[:32],
        "intent": intent["intent"] | {"request": request, "update": 3},
    }
    admit(home, fresh)
    before = lifecycle.snapshot(home)
    if resolved:
        assert cycle(home)
        assert intake.status(home, "3", 42, 7)["outcome"] == "completed"
        assert intake.status(home, "2", 42, 7)["reason"] == "Worker stopped."
        assert not cycle(home)
    else:
        for _ in range(2):
            try:
                cycle(home)
            except ValueError as error:
                assert "another engine" in str(error)
            else:
                raise AssertionError(
                    "Native dispatch crossed an unresolved historical claim"
                )
        assert lifecycle.snapshot(home) == before
        assert "unresolved" in intake.status(home, "2", 42, 7)["reason"]
        assert not (home / "effects").exists()
    with receipts.transaction(home, write=True) as (_, append):
        try:
            append(attempt, fingerprint, "removed")
        except ValueError as error:
            assert "read-only" in str(error)
        else:
            raise AssertionError("Retired stage receipt was changed")


def stop_race(home, action):
    intent = seed(home)
    admit(home, intent)
    original = dispatch.Attempt.review

    def stop(runner, evidence, context):
        restrict(home, intent, action)
        return original(runner, evidence, context)

    with patch.object(dispatch.Attempt, "review", stop):
        assert not cycle(home)
    verify_terminal(home, intent, "interrupted", 1, 0)
    assert "review" not in (home / "effects").read_text().splitlines()


def hold_before_claim(home):
    intent = seed(home)
    admit(home, intent)
    original = dispatch.connect

    @contextmanager
    def hold(*args):
        with original(*args) as channel:
            lifecycle.fence(home)
            yield channel

    with patch.object(dispatch, "connect", hold):
        try:
            cycle(home)
        except ValueError as error:
            assert "sleep fence" in str(error)
        else:
            raise AssertionError("Dispatch reached the native claim while held.")
    records = lifecycle.snapshot(home)
    assert not history(records, intent["attempt"])
    grant = next(r for r in records if r["kind"] == "repository-reservation")
    assert not (home / "effects").exists()
    assert lifecycle.clear_after_wake(home, ROOT, image="sha256:" + "a" * 64) is None
    assert cycle(home)
    assert grant in lifecycle.snapshot(home)
    verify_terminal(home, intent, "completed", 1, 1)


def revoke_during_rework(home):
    intent = seed(home, limits=LIMITS | {"checks": 2, "model_iterations": 10})
    admit(home, intent)
    original = dispatch.connect
    connections = 0

    @contextmanager
    def revoke(*args):
        nonlocal connections
        connections += 1
        with original(*args) as channel:
            if connections == 3:
                restrict(home, intent, "revoke")
            yield channel

    with patch.object(dispatch, "connect", revoke):
        assert not cycle(home, accepted=False)
    verify_terminal(home, intent, "interrupted", 1, 1)
    assert (home / "effects").read_text().splitlines().count("review") == 1


def expire_before_completion(home):
    intent = seed(home)
    admit(home, intent)
    original = dispatch.Journal.reconcile

    def expire(journal, root, bound, fingerprint):
        grant = next(
            r for r in lifecycle.snapshot(home) if r["kind"] == "repository-reservation"
        )
        with patch.object(time, "monotonic_ns", return_value=grant["deadline_ns"]):
            return original(journal, root, bound, fingerprint)

    with patch.object(dispatch.Journal, "reconcile", expire):
        assert not cycle(home)
    assert "patch" not in verify_terminal(home, intent, "interrupted", 1, 1)


if __name__ == "__main__":
    os.umask(0o077)
    installed_runtime(ROOT)
    sys.path.insert(0, os.environ["EMURU_HERMES_ROOT"])
    for case in (
        "before-admission",
        "receipt-before-marker",
        "after-admission",
        "after-card",
        "before-claim",
        "after-claim",
        "after-unblock",
        "before-check",
        "after-check",
        "before-review",
        "after-review",
        "verified",
        "board-done",
        "finished",
        "legacy-finished",
    ):
        with tempfile.TemporaryDirectory() as directory:
            matrix(Path(directory), case)
            print(f"Native recovery {case}: PASS", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        legacy_card(Path(directory))
        print("Historical card readable and never replayed: PASS", flush=True)
    for reserved in (False, True):
        with tempfile.TemporaryDirectory() as directory:
            legacy_admission(Path(directory), reserved)
            print(
                f"Historical admission with reservation={reserved} never replayed: PASS",
                flush=True,
            )
    for resolved in (False, True):
        with tempfile.TemporaryDirectory() as directory:
            legacy_claim(Path(directory), resolved)
            print(
                f"Historical claim with terminal receipt={resolved}: PASS", flush=True
            )
    for action in ("hold", "cancel", "revoke", "stop"):
        with tempfile.TemporaryDirectory() as directory:
            stop_race(Path(directory), action)
            print(f"Native {action} before review: PASS", flush=True)
    for race in (hold_before_claim, revoke_during_rework, expire_before_completion):
        with tempfile.TemporaryDirectory() as directory:
            race(Path(directory))
            print(f"Native {race.__name__}: PASS", flush=True)
