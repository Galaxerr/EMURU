import hashlib
from types import SimpleNamespace

import pytest
from historical_coder_case import qualification_fixture

from emuru.projects.coder.history import coder_history as coder_board
from emuru.vault.mutations import _write_new


def test_attachment_verification_reopens_exact_retained_bytes(tmp_path):
    _, grant = qualification_fixture(tmp_path / "fixture")
    folder = tmp_path / "attempt"
    folder.mkdir(mode=0o700)
    attachments = []
    expected = {}
    for name, content in (("evidence.json", b"{}"), ("diff.patch", b"diff\n")):
        path = folder / name
        path.write_bytes(content)
        path.chmod(0o600)
        expected[name] = hashlib.sha256(content).hexdigest()
        attachments.append(
            SimpleNamespace(
                filename=name,
                stored_path=str(path),
                size=len(content),
                uploaded_by="emuru-coder-runner",
            )
        )

    class Board:
        @staticmethod
        def list_attachments(_db, _task_id):
            return attachments

    verified = coder_board._verify_artifact_rows(
        Board(), object(), "t_123abc", grant, folder, expected
    )
    assert set(verified) == {"evidence.json", "diff.patch"}
    (folder / "diff.patch").write_bytes(b"evil\n")
    with pytest.raises(ValueError, match="content digest"):
        coder_board._verify_artifact_rows(
            Board(), object(), "t_123abc", grant, folder, expected
        )


def test_reopen_historical_coder_failure_and_process_receipt(tmp_path):
    import json
    import shutil
    from pathlib import Path

    from historical_coder_case import historical_attempt

    from emuru.projects.scout import digest, encoded

    repo, grant = qualification_fixture(tmp_path / "fixture")
    projects = tmp_path / "emuru-projects"
    projects.mkdir(mode=0o700)
    folder = historical_attempt(tmp_path, grant)
    task = grant["task"]
    run = {"task": task, "run": 1}
    fixture = Path(__file__).parents[1] / "fixtures/historical-coder-failed.json"
    evidence = json.loads(fixture.read_text())
    evidence.update(
        grant_sha256=digest(grant),
        source_head=grant["baseline"],
        task_head=grant["baseline"],
    )
    assert evidence["native_task_run"] == run
    for name in ("initial-source", "final-source", "source"):
        tree = folder / name
        tree.mkdir(mode=0o700)
        for relative in grant["read_files"]:
            shutil.copyfile(repo / relative, tree / relative)
            (tree / relative).chmod(0o444 if name != "source" else 0o644)
        if name != "source":
            tree.chmod(0o555)
    processes = [
        {"name": "emuru-coder-check-12345678", "kind": "check", "phase": phase}
        for phase in ("starting", "stopped")
    ]
    for name, data in {
        "run.json": encoded(run),
        "processes.jsonl": b"".join(encoded(row) + b"\n" for row in processes),
        "evidence.json": encoded(evidence),
        "diff.patch": b"",
    }.items():
        _write_new(folder, name, data)

    class Board:
        def latest_run(self, db, task_id):
            assert task_id == task
            return SimpleNamespace(
                id=1,
                task_id=task,
                profile="emuru-coder",
                status="blocked",
                outcome="blocked",
                ended_at=123,
            )

        def list_attachments(self, db, task_id):
            assert task_id == task
            return [
                SimpleNamespace(
                    filename=name,
                    stored_path=str(folder / name),
                    size=(folder / name).stat().st_size,
                    uploaded_by="emuru-coder-runner",
                )
                for name in ("evidence.json", "diff.patch")
            ]

    card = SimpleNamespace(id=task, status="blocked", current_run_id=None, result=None)
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    report = coder_board.status(Board(), None, card, tmp_path, tmp_path)
    assert (report["status"], report["run"]) == ("tests_failed", 1)
    assert (
        report["evidence"]["evidence_sha256"]
        == hashlib.sha256(before[folder / "evidence.json"]).hexdigest()
    )
    assert {p: p.read_bytes() for p in before} == before
