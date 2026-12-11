"""Read one repository's default-branch ruleset under a separate identity."""

import argparse
import errno
import fcntl
import http.client
import os
import re
import resource
import socket
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

from emuru.projects import github_app as app
from emuru.projects.repository_channel import RepositoryChannel
from emuru.projects.repository_publication import branch_name
from emuru.projects.scout import digest

PUBLISHER_UID = 20002
VERIFIER_UID = 20003
SOCKET_NAME = "verify.sock"
DEADLINE = 15


def ruleset_version(ruleset, repository, rule_id):
    if not (
        type(ruleset.get("id")) is int
        and ruleset["id"] == rule_id
        and ruleset.get("target") == "branch"
        and ruleset.get("source_type") == "Repository"
        and ruleset.get("source") == repository
        and ruleset.get("enforcement") == "active"
        and ruleset.get("conditions")
        == {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}
        and isinstance(ruleset.get("rules"), list)
        and any(rule.get("type") == "update" for rule in ruleset["rules"])
    ):
        return None
    updated = ruleset.get("updated_at")
    if not isinstance(updated, str):
        return None
    try:
        version = datetime.fromisoformat(updated)
        if version.tzinfo is None:
            return None
        version = version.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return digest([version.isoformat(), ruleset["rules"]])


def verify(request):
    path = Path(app.KEY_PARENT) / "ruleset-verifier" / SOCKET_NAME
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(DEADLINE)
        deadline = time.monotonic() + DEADLINE
        connection.connect(str(path))
        channel = RepositoryChannel(connection, VERIFIER_UID, VERIFIER_UID, deadline)
        channel.send(request)
        return channel.receive() == {"verified": request}


def check(request, name, repository_id, token, *, api=app.api):
    repository = f"{app.OWNER}/{app.repository_name(name)}"
    rule_id = request.get("ruleset_id")
    app.require(
        request.get("repository") == repository
        and type(request.get("repository_id")) is int
        and request["repository_id"] == repository_id
        and type(rule_id) is int
        and rule_id > 0,
        "Ruleset verifier repository or ruleset identity differs.",
    )
    default = branch_name(request.get("default"))
    path = f"/repos/{repository}"
    metadata = api("GET", path, bearer=token)
    app.require(
        app.repository_matches(metadata, name, repository_id)
        and metadata.get("default_branch") == default,
        "Ruleset verifier repository or default branch changed.",
    )
    ruleset = api(
        "GET", f"{path}/rulesets/{rule_id}?includes_parents=false", bearer=token
    )
    version = ruleset_version(ruleset, repository, rule_id)
    app.require(
        version is not None
        and version == request.get("version")
        and ruleset.get("bypass_actors") == [],
        "Ruleset verifier cannot confirm the exact policy without bypass actors.",
    )


def read_token(path):
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as file:
        info = os.fstat(file.fileno())
        app.require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == VERIFIER_UID
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) in {0o400, 0o600},
            "Unexpected ruleset verifier credential file permissions.",
        )
        token = file.read(4097).removesuffix(b"\n")
    app.require(
        len(token) <= 4096 and re.fullmatch(rb"github_pat_[A-Za-z0-9_]+", token),
        "Expected a repository-scoped fine-grained token.",
    )
    return token.decode("ascii")


def serve(folder, name, repository_id, token_path):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    app.repository_name(name)
    info = folder.lstat()
    app.require(
        (os.getuid(), os.getgid()) == (VERIFIER_UID, VERIFIER_UID)
        and (info.st_uid, info.st_gid, info.st_mode)
        == (VERIFIER_UID, PUBLISHER_UID, stat.S_IFDIR | 0o2750)
        and set(os.getgroups()) <= {VERIFIER_UID}
        and repository_id > 0,
        "Unexpected ruleset verifier identity or socket directory permissions.",
    )
    read_token(token_path)
    os.umask(0o117)
    with (
        (folder / "verifier.lock").open("a") as lock,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = folder / SOCKET_NAME
        if path.exists():
            app.require(
                stat.S_ISSOCK(path.lstat().st_mode), "Unexpected verifier socket path."
            )
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                app.require(
                    probe.connect_ex(str(path)) == errno.ECONNREFUSED,
                    "Verifier socket is in use.",
                )
            path.unlink()
        listener.bind(str(path))
        listener.listen(2)
        while True:
            connection, _ = listener.accept()
            with connection:
                try:
                    channel = RepositoryChannel(
                        connection,
                        PUBLISHER_UID,
                        PUBLISHER_UID,
                        time.monotonic() + DEADLINE,
                    )
                    request = channel.receive()
                    check(request, name, repository_id, read_token(token_path))
                    channel.send({"verified": request})
                except (
                    http.client.HTTPException,
                    OSError,
                    ValueError,
                    TypeError,
                    LookupError,
                    AttributeError,
                    app.QualificationError,
                ):
                    continue


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket_directory", type=Path)
    parser.add_argument("repository")
    parser.add_argument("repository_id", type=int)
    parser.add_argument("token_file", type=Path)
    args = parser.parse_args()
    serve(args.socket_directory, args.repository, args.repository_id, args.token_file)
