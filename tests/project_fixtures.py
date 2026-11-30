"""Shared supervisor admission and authenticated control fixtures."""

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from historical_coder_case import qualification_fixture
from project_board_case import SPEC

from emuru.projects import board, supervisor
from emuru.projects.coder.history import coder_history as coder_board
from emuru.projects.scout import digest
from emuru.projects.spec import spec_markdown
from emuru.projects.supervisor_controls import owner_control
from emuru.telegram.queue import TelegramQueue, load_telegram_settings
from emuru.vault import mutations

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def enrollment(tmp_path, monkeypatch):
    _, grant = qualification_fixture(tmp_path / "fixture")
    home = tmp_path / "profile"
    (home / "emuru-projects").mkdir(mode=0o700, parents=True)
    home.chmod(0o700)
    (home / "emuru-projects/scout.lock").touch(mode=0o600)
    grant["project"] = board._digest(
        [str(grant["owner"]), str(grant["bot"]), str(home), "10_Projects/Test.md"]
    )
    policy = tmp_path / "grant.json"
    policy.write_text(json.dumps(grant))
    policy.chmod(0o600)
    card = SimpleNamespace(
        id=grant["task"],
        tenant=grant["project"],
        current_run_id=None,
        status="blocked",
        assignee=None,
        created_by="emuru-owner",
        scout_children=[],
        body=json.dumps(
            {
                "schema": 1,
                "proposal": grant["proposal"],
                "revision": grant["revision"],
                "approval": grant["approval"],
                "task": SPEC["tasks"][0],
            }
        ),
    )

    class Native:
        def get_task(self, _db, task):
            assert task == card.id
            return card

        def list_tasks(self, _db, **_kwargs):
            return [card, *card.scout_children]

    @contextmanager
    def readonly(*_):
        yield Native(), None

    monkeypatch.setattr(board, "project_board_readonly", readonly)
    monkeypatch.setattr(coder_board, "ensure_idle", lambda *a, **kw: None)
    monkeypatch.setattr(supervisor, "boot_id", lambda: "boot-one")
    monkeypatch.setattr(supervisor.time, "monotonic_ns", lambda: 1000000000)
    return home, policy, grant, card


@pytest.fixture
def scout_enrollment(enrollment, monkeypatch):
    home, policy, grant, card = enrollment
    preview = {
        "path": "10_Projects/Test.md",
        "current": True,
        "after_revision": grant["revision"],
        "approval_digest": grant["approval"],
        "content": spec_markdown(SPEC),
    }
    monkeypatch.setattr(
        supervisor.mutations, "approved_project", lambda *a, **kw: preview
    )
    scout = policy.with_name("scout-policy.json")
    scout.write_text(
        json.dumps(
            {
                "schema": 1,
                "repository": grant["repository"],
                "path": grant["path"],
                "baseline": grant["baseline"],
                "files": grant["read_files"],
                "tasks": [card.id],
                "timeout_seconds": 120,
            }
        )
    )
    scout.chmod(0o600)
    return home, policy, grant, card, scout


def enroll_scout(home, scout, card, image="sha256:" + "a" * 64, **kwargs):
    return supervisor.enroll(
        home, home, ROOT, "scout", scout, card.id, image, owner=42, bot=7, **kwargs
    )


def durable(home):
    return {
        str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()
    }


@pytest.fixture
def controls(scout_enrollment, monkeypatch):
    home, _, grant, card, scout = scout_enrollment
    enroll_scout(home, scout, card)
    queue = TelegramQueue(
        home / "emuru-telegram/queue.sqlite3",
        load_telegram_settings(ROOT / "infra/hermes/telegram-settings.json"),
        grant["owner"],
        clock=lambda: 100000,
    )

    def deliver(action, token, uid):
        text = f"/project {action} {grant['proposal']} {card.id} {token}"
        queue.stage(
            grant["bot"],
            [
                {
                    "update_id": uid,
                    "message": {
                        "message_id": uid,
                        "date": 100000,
                        "chat": {"id": grant["owner"], "type": "private"},
                        "from": {"id": grant["owner"], "is_bot": False},
                        "text": text,
                    },
                }
            ],
            "emuru",
        )
        row = queue.claim(grant["bot"], "emuru")
        assert row["update_id"] == uid
        request, _ = mutations.begin_request(
            home, home, grant["owner"], grant["bot"], uid, text, fresh=True
        )
        result = owner_control(
            home, home, ROOT, text, grant["owner"], grant["bot"], request, uid
        )
        queue.finish(row["sequence"], True)
        return result, request, text

    yield home, grant, card, queue, deliver
    queue.close()


@pytest.fixture
def registered_scout(scout_enrollment):
    home, _coder_policy, grant, card, scout = scout_enrollment
    policy = json.loads(scout.read_text())
    supervisor.enroll(
        home,
        home,
        ROOT,
        "scout",
        scout,
        card.id,
        "sha256:" + "a" * 64,
        owner=grant["owner"],
        bot=grant["bot"],
    )
    worker_grant = {
        key: policy[key]
        for key in ("repository", "baseline", "files", "timeout_seconds")
    }
    worker_grant.update(
        source_task=card.id,
        repository_id=digest([policy["repository"], policy["path"]]),
        report_sha256="f" * 64,
    )
    return home, grant, card, policy, worker_grant
