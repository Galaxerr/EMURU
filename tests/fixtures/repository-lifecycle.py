"""Seed synthetic history and reopen its receipts through the running publisher."""

import hashlib
import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from emuru.hermes.profile import profile_home
from emuru.projects.publication_service import STATE, call
from emuru.projects.repository_publication import Publisher


def publication_digest():
    return hashlib.sha256((STATE / "publication.sqlite").read_bytes()).hexdigest()


def publish():
    def push(effect, changes, claim):
        claim()
        return {"activity": 123, "actor": "fixture"}

    publisher = Publisher(
        STATE,
        SimpleNamespace(
            name="fixture",
            repository_id=72,
            prepare_push=lambda *_: {"expected": "0" * 40, "commit": "a" * 40},
            push=push,
        ),
    )
    binding = {
        "attempt": "d" * 32,
        "evidence": "e" * 64,
        "baseline": "b" * 40,
        "owner": 42,
        "bot": 7,
        "policy": 1,
        "policy_expires": 4102444800,
        "seed": None,
    }
    preview = publisher.preview(
        binding,
        {"operation": "push", "branch": "release/fixture"},
        {"app.py": "pass\n"},
        "preview-request",
    )
    report = publisher.approve(
        preview["id"], binding, "approval-request", ci_disabled=True
    )
    assert report["status"] == "published" and report["receipt"]["activity"] == 123
    print(preview["id"])
    print(publication_digest())


def historical(action):
    from emuru.projects import supervisor_lifecycle
    from emuru.projects.coder import coder_journal as history
    from emuru.projects.supervisor import dispatcher_lock

    home = profile_home()
    journal = history.Journal(home)
    if action == "claim":
        runtime = Path(os.environ["EMURU_HERMES_ROOT"])
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        sys.path[:0] = [
            str(runtime),
            str(runtime / ".venv" / "lib" / version / "site-packages"),
        ]
        fixture = runpy.run_path("/repository-recovery.py")
        intent = fixture["seed"](home)
        fixture["admit"](home, intent)
        fixture["intake"].materialize(home, "approved")
        attempt = intent["attempt"]
        fingerprint = journal.binding(attempt)
        with (
            patch.object(history, "require_native_write"),
            history.transaction(home, write=True) as (_, append),
        ):
            append(attempt, fingerprint, "claim", engine="legacy-worker")
        with dispatcher_lock(home):
            supervisor_lifecycle.fence(home)
        try:
            journal.pending()
        except ValueError as error:
            assert "another engine" in str(error)
        else:
            raise AssertionError("Native dispatch accepted historical ownership")
    else:
        with history.transaction(home) as (records, _):
            (attempt,) = history.pending(records)
        fingerprint = journal.binding(attempt)
        evidence = journal.store_evidence(
            attempt, {"reason": "Fixture worker stopped."}
        )
        # The fixture records terminal proof without starting a retired executor.
        with (
            patch.object(history, "require_native_write"),
            history.transaction(home, write=True) as (_, append),
        ):
            append(
                attempt,
                fingerprint,
                "finished",
                outcome="interrupted",
                evidence=evidence,
            )


if __name__ == "__main__":
    os.umask(0o077)
    os_action = sys.argv[1]
    if os_action == "publish":
        publish()
    elif os_action == "receipt-bytes":
        print(publication_digest())
    elif os_action in {"claim", "resolve"}:
        historical(os_action)
    else:
        report = call(
            {"kind": "status", "identifier": os_action, "owner": 42, "bot": 7}
        )
        assert report["status"] == "published" and report["receipt"]["activity"] == 123
        print(json.dumps(report, sort_keys=True))
