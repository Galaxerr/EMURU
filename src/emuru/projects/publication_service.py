"""Dedicated publisher process and peer-authenticated private socket."""

import fcntl
import http.client
import json
import logging
import os
import resource
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

from emuru.projects import github_app
from emuru.projects.github_transport import GitHub
from emuru.projects.repository_channel import RepositoryChannel
from emuru.projects.repository_publication import PublicationError, Publisher, require
from emuru.projects.ruleset_verifier import PUBLISHER_UID, VERIFIER_UID
from emuru.vault.mutations import directory, private_directory

SOCKET = Path("/run/emuru-publication/publisher.sock")
STATE = Path("/var/lib/emuru-publication")
DEADLINE = 135


def call(message, *, guard=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(DEADLINE)
        connection.connect(str(SOCKET))
        channel = RepositoryChannel(
            connection, PUBLISHER_UID, PUBLISHER_UID, time.monotonic() + DEADLINE
        )
        channel.send(message)
        response = channel.receive()
        if message["kind"] in {"approve", "create"} and response == {
            "ready": message["identifier"]
        }:
            if guard is not None:
                guard()
            channel.send({"continue": message["identifier"]})
            response = channel.receive()
    if "error" in response:
        raise PublicationError(response["error"])
    return response


def dispatch(publisher, message, confirm=None):
    kind = message.pop("kind")
    if kind in {"create", "creation-status"}:
        require(
            os.environ.get("EMURU_REPOSITORY_CREATION") == "1",
            "GitHub repository creation is disabled.",
        )
        if kind == "creation-status":
            return publisher.creation_status(**message)
        require(confirm is not None, "Active owner approval required.")
        return publisher.create(**message, guard=confirm)
    if kind in {"preview", "check-branch"}:
        if created := message.pop("created", None):
            publisher = publisher.for_creation(
                created["name"], created["repository_id"]
            )
        if kind == "check-branch":
            publisher.require_creation_identity()
            if "baseline" in message:
                require(
                    created is not None, "A confirmed managed repository is required."
                )
                return publisher.reconcile_branch(**message)
            publisher.remote_call(
                publisher.remote.check_working_branch, message["branch"]
            )
            return {"status": "permitted"}
        return publisher.preview(**message)
    if kind in {"approve", "status", "lookup"}:
        _, effect = publisher.row(message["identifier"])
        if not publisher.matches_remote(effect):
            publisher = publisher.for_creation(
                effect["repository"].split("/")[-1], effect["repository_id"]
            )
    if kind == "approve":
        return publisher.approve(**message, guard=confirm)
    if kind == "status":
        return publisher.status(**message)
    if kind == "lookup":
        row, effect = publisher.row(message["identifier"])
        require(
            (effect["owner"], effect["bot"]) == (message["owner"], message["bot"]),
            "Unknown publication preview.",
        )
        return publisher.report(row, effect)
    raise PublicationError("Unsupported publication action.")


def accept_connections(listener):
    listener.settimeout(60)
    while True:
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        yield connection


def serve():
    logging.basicConfig(level=logging.INFO)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    owner = int(os.environ["EMURU_PUBLICATION_OWNER_UID"])
    group = int(os.environ["EMURU_PUBLICATION_OWNER_GID"])
    require(
        (os.getuid(), os.getgid()) == (PUBLISHER_UID, PUBLISHER_UID)
        and owner not in {0, PUBLISHER_UID, VERIFIER_UID, 20001}
        and group not in {0, PUBLISHER_UID, VERIFIER_UID, 20001}
        and set(os.getgroups()) <= {group, PUBLISHER_UID},
        "Publisher and owner must have separate service identities.",
    )
    with directory(STATE) as state:
        private_directory(state)
    with directory(SOCKET.parent) as folder:
        info = os.fstat(folder)
        require(
            (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            == (PUBLISHER_UID, group, 0o750),
            "Unexpected publication socket directory permissions.",
        )
    with (
        STATE.joinpath("publisher.lock").open("a") as lock,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        SOCKET.unlink(missing_ok=True)
        listener.bind(str(SOCKET))
        os.chown(SOCKET, -1, group)
        SOCKET.chmod(0o660)
        listener.listen(2)
        publisher = Publisher(
            STATE,
            GitHub(
                os.environ["EMURU_PUBLICATION_GITHUB_REPOSITORY"],
                int(os.environ["EMURU_PUBLICATION_GITHUB_REPOSITORY_ID"]),
            ),
        )
        for connection in accept_connections(listener):
            with connection:
                try:
                    channel = RepositoryChannel(
                        connection, owner, group, time.monotonic() + DEADLINE
                    )
                except (PermissionError, OSError):
                    continue
                try:

                    def confirm(identifier, channel=channel):
                        channel.send({"ready": identifier})
                        require(
                            channel.receive() == {"continue": identifier},
                            "Owner approval connection ended.",
                        )

                    reply = dispatch(publisher, channel.receive(), confirm)
                except (PublicationError, github_app.QualificationError) as error:
                    reply = {"error": str(error)}
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    LookupError,
                    AttributeError,
                    sqlite3.Error,
                    http.client.HTTPException,
                    subprocess.SubprocessError,
                ):
                    reply = {
                        "error": "Publication refused or unavailable. Check its exact preview status before proceeding."
                    }
                try:
                    channel.send(reply)
                except OSError:
                    pass


def verify_rotation():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    require(
        (os.getuid(), os.getgid()) == (PUBLISHER_UID, PUBLISHER_UID),
        "Run verification as the publisher identity.",
    )
    name = os.environ["EMURU_PUBLICATION_GITHUB_REPOSITORY"]
    repository_id = int(os.environ["EMURU_PUBLICATION_GITHUB_REPOSITORY_ID"])
    result = github_app.verify(github_app.APP_ID, [name])
    require(
        result["verified_repositories"][0]["id"] == repository_id,
        "Replacement key verified a different repository ID.",
    )
    print(json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1:] == ["verify-identity"]:
        try:
            verify_rotation()
        except (
            PublicationError,
            github_app.QualificationError,
            OSError,
            ValueError,
            LookupError,
            TypeError,
            AttributeError,
            http.client.HTTPException,
            subprocess.SubprocessError,
        ):
            raise SystemExit("GitHub App identity verification failed.") from None
    elif len(sys.argv) == 1:
        serve()
    else:
        raise SystemExit("Unsupported publisher command.")
