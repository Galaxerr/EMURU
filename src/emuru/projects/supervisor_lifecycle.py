"""Profile-wide service fence; callers hold the service lifecycle lock."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from emuru.projects import supervisor
from emuru.projects.coder.history import coder_history as coder_board
from emuru.projects.supervisor import dispatcher_lock
from emuru.projects.supervisor_scout import unresolved

FENCE_SCHEMA = 1


def fenced(records):
    return next(
        (r["active"] for r in reversed(records) if r["kind"] == "sleep-fence"), False
    )


def require_admission(records):
    if fenced(records):
        raise ValueError("Profile sleep fence active; no new stage admitted.")


def validate_record(value):
    if (
        set(value) != {"schema", "kind", "generation", "previous", "active"}
        or type(value["active"]) is not bool
    ):
        raise ValueError("Supervisor sleep fence invalid; preserve newest state.")


def fence(home):
    if not supervisor.enabled(home):
        return
    with supervisor._locked(home, write=True) as (parent, size, marker):
        records, size = supervisor._records(parent, size, marker)
        if not fenced(records):
            supervisor._append(
                Path(home) / "emuru-projects/supervisor",
                records,
                size,
                {"kind": "sleep-fence", "active": True},
                emergency=True,
            )


def snapshot(home):
    with supervisor._locked(home) as (parent, size, marker):
        return supervisor._records(parent, size, marker)[0]


def check_compatible(home, root):
    """Check newest facts before an executor may synchronize or mutate its profile."""
    if not supervisor.enabled(home):
        return
    records = snapshot(home)
    from emuru.projects.repository_authority import KINDS
    from emuru.projects.repository_lifecycle import KIND

    if any(r["kind"] == "repository-preview" for r in records):
        candidate = Path(root) / "src/emuru/projects/repository_intent.py"
        if (
            not candidate.is_file()
            or 'PREVIEW = "repository-preview"' not in candidate.read_text()
        ):
            raise ValueError(
                "Repository confirmation state incompatible; refuse rollback."
            )
    if any(
        r["kind"] == "repository-intent-prepared"
        or (r["kind"] == "repository-intent-refused" and "reason" in r)
        for r in records
    ):
        candidate = Path(root) / "src/emuru/projects/repository_intent.py"
        if (
            not candidate.is_file()
            or 'PREPARED = "repository-intent-prepared"' not in candidate.read_text()
        ):
            raise ValueError("Repository recovery state incompatible; refuse rollback.")
    for phase in {"native-observed", "native-terminal"} & {
        r.get("phase") for r in records
    }:
        candidate = Path(root) / "src/emuru/projects/repository_lifecycle.py"
        if not candidate.is_file() or f'"{phase}":' not in candidate.read_text():
            raise ValueError("Repository recovery state incompatible; refuse rollback.")
    if any(
        r["kind"] in {KIND, "repository-intent", "repository-intent-refused"}
        for r in records
    ):
        candidate = Path(root) / "src/emuru/projects/repository_lifecycle.py"
        if not candidate.is_file() or "SCHEMA = 1\n" not in candidate.read_text():
            raise ValueError("Repository launcher state incompatible; refuse rollback.")
    if any(r["kind"] in KINDS for r in records):
        candidate = Path(root) / "src/emuru/projects/repository_authority.py"
        source = candidate.read_text() if candidate.is_file() else ""
        if "SCHEMA = 1\n" not in source or any(
            r["kind"] in KINDS and r["kind"] not in source for r in records
        ):
            raise ValueError(
                "Repository authority state incompatible; refuse rollback."
            )
    if any("execution_authorization" in r for r in records):
        candidate = Path(root) / "src/emuru/projects/supervisor.py"
        if (
            not candidate.is_file()
            or "EXECUTION_AUTHORIZATION_SCHEMA = 1\n" not in candidate.read_text()
        ):
            raise ValueError(
                "Execution authorization state incompatible; preserve newest state and refuse rollback."
            )
    if any(
        r["kind"] in {"batch-allowance", "batch-task", "batch-control"} for r in records
    ):
        candidate = Path(root) / "src/emuru/projects/continuation_batch.py"
        if not candidate.is_file() or "def require_task(" not in candidate.read_text():
            raise ValueError(
                "Batch state incompatible; preserve newest state and refuse rollback."
            )
    with supervisor._locked(home) as (_, _, marker):
        if marker["schema"] == supervisor.CONTINUATION_SCHEMA:
            candidate = Path(root) / "src/emuru/projects/supervisor.py"
            if (
                not candidate.is_file()
                or "CONTINUATION_SCHEMA = 2\n" not in candidate.read_text()
            ):
                raise ValueError(
                    "Continuation state incompatible; preserve newest state and refuse rollback."
                )
    source = Path(root) / "src/emuru/projects/supervisor_lifecycle.py"
    if not source.is_file() or "FENCE_SCHEMA = 1\n" not in source.read_text():
        raise ValueError(
            "Supervisor state incompatible; preserve newest state and refuse rollback."
        )


def require_absent(kind, identity):
    from emuru.projects.process_limits import bounded_process

    command = [
        "docker",
        *(["network"] if kind == "network" else []),
        "inspect",
        identity,
    ]
    result = bounded_process(command, b"", 5, 65536)
    message = result["stderr"].strip().casefold()
    nouns = ("network",) if kind == "network" else ("object", "container")
    missing = {
        text
        for noun in nouns
        for text in (
            f"error: no such {noun}: {identity}",
            f"error response from daemon: no such {noun}: {identity}",
            f"error response from daemon: {noun} {identity} not found",
        )
    }
    if not result["exit_code"] or message not in missing:
        raise ValueError("Exact project resource stop unproven; sleep fence retained.")


def inspect_idle(home, root, records, *, host=True, native=True):
    """A free lock alone proves nothing about a dead launcher's surviving work."""
    from emuru.projects.board import running_repository_cards
    from emuru.projects.repository_lifecycle import pending

    if pending(records):
        raise ValueError("Repository work active or uncertain; sleep fence retained.")
    if running_repository_cards(home):
        raise ValueError(
            "Native repository board owns active work; sleep fence retained."
        )
    if unresolved(records):
        raise ValueError("Project work active or uncertain; sleep fence retained.")
    for stage in records:
        if (
            stage["kind"] not in {"stage", "coder-stage", "reviewer-stage"}
            or stage["phase"] != "admitted"
        ):
            continue
        if host and not coder_board.launcher_stopped(stage["launcher"]):
            raise ValueError(
                "Project launcher active or uncertain; sleep fence retained."
            )
        events = [r for r in records if r.get("admission") == stage["generation"]]
        if stage["kind"] == "stage":
            from emuru.projects.supervisor_scout import all_stopped, projection

            stopped = not host or all_stopped(records, stage)
        else:
            from emuru.projects.coder.history.coder_supervised_history import (
                projection,
                resources_stopped,
            )

            stopped = not host or resources_stopped(events)
        if not stopped:
            raise ValueError("Project resources uncertain; sleep fence retained.")
        if host:
            for event in events:
                if event[
                    "phase"
                ] == "client-bound" and not coder_board.launcher_stopped(
                    event["process"]
                ):
                    raise ValueError("Project client active; sleep fence retained.")
                if event["phase"] == "created":
                    require_absent("container", event["container_id"])
                elif event["phase"] == "network-created":
                    require_absent("network", event["network_id"])
        if native:
            enrollment = next(
                r for r in records if r["generation"] == stage["enrollment"]
            )
            detail = projection(home, root, records, enrollment)
            if detail.get("execution") != "finished":
                raise ValueError("Project outcome uncertain; sleep fence retained.")
    if not native:
        return
    from emuru.vault.mutations import _read_database

    folder = Path(home) / "emuru-projects"
    attempts = folder / "coder-attempts"
    try:
        coder_board.ensure_idle(home, root, None)
    except (FileNotFoundError, ModuleNotFoundError):
        if attempts.exists() or attempts.is_symlink():
            raise
        agents = (coder_board.CODER, coder_board.SCOUT, "emuru-reviewer")
        active = sorted(coder_board.ACTIVE)
        slots = ", ".join("?" for _ in active)
        try:
            with _read_database(folder / "kanban.db") as db:
                legacy = db.execute(
                    f"SELECT 1 FROM tasks WHERE assignee IN (?, ?, ?) AND status IN ({slots}) LIMIT 1",
                    (*agents, *active),
                ).fetchone()
        except FileNotFoundError:
            if any(r["kind"] == "repository-intent" for r in records):
                raise ValueError(
                    "Project board disappeared; sleep fence retained."
                ) from None
        else:
            if legacy:
                raise ValueError("Another Scout or coder task is active or unresolved.")


@contextmanager
def sleeping(home, root):
    """Fence before any inspection; never wait for the lifetime lock."""
    if not supervisor.enabled(home):
        yield
        return
    fence(home)
    with dispatcher_lock(Path(home)):
        records = snapshot(home)
        inspect_idle(home, root, records)
        yield


def wake_inspection(home, root, *, rollback=False):
    """Read only, including when diagnostics must retain uncertain ownership."""
    if not supervisor.enabled(home):
        return None
    check_compatible(home, root)
    if rollback and not fenced(snapshot(home)):
        raise ValueError("Rollback requires a project sleep fence.")
    try:
        with dispatcher_lock(Path(home), create=not rollback):
            if rollback:
                inspect_idle(home, root, snapshot(home), native=False)
            else:
                inspect_idle(home, root, snapshot(home))
    except (ValueError, OSError, sqlite3.Error, ImportError) as error:
        return f"Project work not proven idle; sleep fence retained ({type(error).__name__})."
    return None


def clear_after_wake(home, root, *, image):
    if not supervisor.enabled(home):
        return None
    check_compatible(home, root)
    try:
        with dispatcher_lock(Path(home)):
            records = snapshot(home)
            if not fenced(records):
                return None
            # Source/pin/schema must match before clearing any restriction.
            for enrollment in (
                r
                for r in records
                if r["kind"] == "enrollment" and r["stage"] == "scout"
            ):
                if enrollment["identity"] != supervisor.identity(root, image):
                    raise ValueError("Supervisor source/image/pin/schema incompatible.")
            inspect_idle(home, root, records)
            with supervisor._locked(home, write=True) as (parent, size, marker):
                current, size = supervisor._records(parent, size, marker)
                if current != records:
                    raise ValueError("Supervisor changed during wake inspection.")
                supervisor._append(
                    Path(home) / "emuru-projects/supervisor",
                    current,
                    size,
                    {"kind": "sleep-fence", "active": False},
                )
    except (ValueError, OSError, sqlite3.Error, ImportError) as error:
        return f"Project work not proven idle; sleep fence retained ({type(error).__name__})."
    return None
