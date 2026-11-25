"""Initialize only a freshly selected, catalogued project destination."""

import json
import os
import tempfile
from pathlib import Path

from emuru.projects.coder_board import _write_new
from emuru.projects.coder_runtime import _read_private
from emuru.projects.scout import digest, encoded, git, selected_path
from emuru.vault.mutations import (
    _publish_note,
    directory,
    private_directory,
    publish_note,
)


def _folder(home, repository):
    return Path(home) / "emuru-projects/local-projects" / repository


def read_choice(home, repository):
    try:
        return json.loads(
            _read_private(_folder(home, repository) / "choice.json", 4096)
        )
    except FileNotFoundError:
        return None


def source_path(home, path, repository):
    folder = _folder(home, repository)
    choice = read_choice(home, repository)
    if choice is None:
        if folder.exists():
            raise ValueError("Project initialization is incomplete.")
        return path
    with directory(path) as fd:
        stat = os.fstat(fd)
        if [str(path), stat.st_dev, stat.st_ino] != choice["destination"]:
            raise ValueError("Selected project destination changed.")
    return folder / "snapshot" if choice["mode"] == "directory" else path


def initialize(home, path, repository, mode, request, *, attempt=None):
    if mode not in {"directory", "git"}:
        raise ValueError("Select git or directory.")
    folder = _folder(home, repository)
    attempt = attempt or request
    with directory(path.parent) as parent:
        private_directory(parent)
        choice = read_choice(home, repository)
        if choice is None:
            if os.path.lexists(path):
                raise FileExistsError(path)
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Prepare off-path. The receipt lets a retry finish the final rename.
            stage = Path(tempfile.mkdtemp(prefix=".emuru-project-", dir=path.parent))
            seed = f"# {repository}\n".encode()
            _write_new(stage, "README.md", seed)
            source = stage
            if mode == "directory":
                source = folder / "snapshot"
                source.mkdir(mode=0o700, exist_ok=True)
                if not (source / "README.md").exists():
                    _write_new(source, "README.md", seed)
            git(source, "init", "--template=", "--initial-branch=main")
            if not (source / ".git/refs/heads/main").exists():
                git(source, "--work-tree", str(source), "add", "--", "README.md")
                git(
                    source,
                    "--work-tree",
                    str(source),
                    "-c",
                    "user.name=EMURU",
                    "-c",
                    "user.email=emuru@localhost",
                    "commit",
                    "-m",
                    "Initialize local project",
                )
            stat = stage.stat()
            choice = {
                "mode": mode,
                "request": request,
                "attempt": attempt,
                "stage": stage.name,
                "destination": [str(path), stat.st_dev, stat.st_ino],
                "baseline": git(source, "rev-parse", "HEAD").decode().strip(),
            }
            os.fsync(parent)
            with directory(folder) as fd:
                private_directory(fd)
                publish_note(fd, "choice.json", encoded(choice), before=None)
        elif choice["attempt"] != attempt or choice["destination"][0] != str(path):
            raise FileExistsError(path)
        elif choice["mode"] != mode:
            raise ValueError(f"Project choice already recorded as {choice['mode']}.")
        if not os.path.lexists(path):
            stage_name = choice["stage"]
            stat = os.stat(stage_name, dir_fd=parent, follow_symlinks=False)
            if [stat.st_dev, stat.st_ino] != choice["destination"][1:]:
                raise ValueError("Prepared project destination changed.")
            _publish_note(parent, stage_name, path.name, create=True)
            os.fsync(parent)
    return source_path(home, path, repository)


def retain_workspace(home, attempt, files, candidate):
    if digest(files) != candidate:
        raise ValueError("Reviewed workspace changed.")
    parent = Path(home) / "emuru-projects/repository-results"
    parent.mkdir(mode=0o700, exist_ok=True)
    target = parent / attempt
    with directory(parent) as fd, tempfile.TemporaryDirectory(dir=parent) as temp:
        private_directory(fd)
        workspace = Path(temp) / "workspace"
        workspace.mkdir(mode=0o700)
        for name, body in files.items():
            path = workspace / selected_path(name)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_new(path.parent, path.name, body.encode())
        workspace.rename(target)
    return str(target)
