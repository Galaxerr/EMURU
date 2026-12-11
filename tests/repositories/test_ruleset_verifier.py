"""Reject unauthenticated and mismatched default-branch policy evidence."""

import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from emuru.projects import github_app as app
from emuru.projects import ruleset_verifier as verifier
from emuru.projects.repository_channel import RepositoryChannel

REPOSITORY = "Galaxerr/project"
RULESET = {
    "id": 123,
    "target": "branch",
    "source_type": "Repository",
    "source": REPOSITORY,
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "rules": [{"type": "update"}],
    "updated_at": "2026-12-06T17:03:34Z",
}
PROOF = {
    "repository": REPOSITORY,
    "repository_id": 72,
    "default": "main",
    "ruleset_id": 123,
    "version": verifier.ruleset_version(RULESET, REPOSITORY, 123),
}


def test_equivalent_offsets_share_the_utc_fingerprint():
    utc = RULESET | {"updated_at": "2026-12-06T17:03:34.971Z"}
    offset = utc | {"updated_at": "2026-12-06T18:03:34.971+01:00"}
    version = verifier.ruleset_version(utc, REPOSITORY, 123)
    assert version and verifier.ruleset_version(offset, REPOSITORY, 123) == version
    assert (
        verifier.ruleset_version(utc | {"updated_at": "invalid"}, REPOSITORY, 123)
        is None
    )


@pytest.mark.parametrize(
    ("request_change", "repo_change", "ruleset_change"),
    [
        ({"repository": "Galaxerr/other"}, {}, {}),
        ({"repository_id": 73}, {}, {}),
        ({"repository_id": True}, {}, {}),
        ({"ruleset_id": "123?other"}, {}, {}),
        ({"ruleset_id": 124}, {}, {}),
        ({}, {"id": 73}, {}),
        ({}, {"owner": {"id": 9}}, {}),
        ({}, {"default_branch": "trunk"}, {}),
        ({}, {}, {"source": "Galaxerr/other"}),
        ({}, {}, {"enforcement": "disabled"}),
        ({}, {}, {"updated_at": "2026-12-06T17:03:35Z"}),
        ({}, {}, {"updated_at": "2026-12-06T17:03:34"}),
        ({}, {}, {"rules": [{"type": "update"}, {"type": "non_fast_forward"}]}),
        ({}, {}, {"bypass_actors": None}),
        ({}, {}, {"bypass_actors": [{"actor_type": "Integration", "actor_id": 8}]}),
    ],
)
def test_rejects_mismatched_administrator_observation(
    request_change, repo_change, ruleset_change
):
    def api(method, path, *, bearer):
        assert method == "GET" and bearer == "admin"
        if path == f"/repos/{REPOSITORY}":
            return {
                "id": 72,
                "owner": {"id": app.OWNER_ID},
                "full_name": REPOSITORY,
                "default_branch": "main",
            } | repo_change
        assert path in {
            f"/repos/{REPOSITORY}/rulesets/{number}?includes_parents=false"
            for number in (123, 124)
        }
        return RULESET | {"bypass_actors": []} | ruleset_change

    with pytest.raises(app.QualificationError):
        verifier.check(PROOF | request_change, "project", 72, "admin", api=api)


def test_administrator_must_explicitly_observe_empty_bypass_list():
    def api(method, path, *, bearer):
        if "/rulesets/" in path:
            return RULESET
        return {
            "id": 72,
            "owner": {"id": app.OWNER_ID},
            "full_name": REPOSITORY,
            "default_branch": "main",
        }

    with pytest.raises(app.QualificationError, match="without bypass actors"):
        verifier.check(PROOF, "project", 72, "admin", api=api)


def test_verifier_socket_authenticates_the_peer_and_exact_response(
    tmp_path, monkeypatch
):
    folder = tmp_path / "ruleset-verifier"
    folder.mkdir()
    monkeypatch.setattr(app, "KEY_PARENT", str(tmp_path))
    uid, gid = os.getuid(), os.getgid()
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(str(folder / verifier.SOCKET_NAME))
        listener.listen(1)
        listener.settimeout(2)

        monkeypatch.setattr(verifier, "VERIFIER_UID", uid + 1)
        with pytest.raises(PermissionError):
            verifier.verify(PROOF)
        connection, _ = listener.accept()
        with connection:
            assert connection.recv(1) == b""

        if uid != gid:
            monkeypatch.setattr(
                verifier,
                "RepositoryChannel",
                lambda sock, _, __, deadline: RepositoryChannel(
                    sock, uid, gid, deadline
                ),
            )
        monkeypatch.setattr(verifier, "VERIFIER_UID", uid)

        def reply(proof):
            connection, _ = listener.accept()
            with connection:
                channel = RepositoryChannel(connection, uid, gid, time.monotonic() + 2)
                assert channel.receive() == PROOF
                channel.send({"verified": proof})

        stale = pool.submit(reply, PROOF | {"version": "old"})
        assert not verifier.verify(PROOF)
        stale.result()
        fresh = pool.submit(reply, PROOF)
        assert verifier.verify(PROOF)
        fresh.result()


def test_verifier_rereads_private_credential_for_each_request(tmp_path, monkeypatch):
    monkeypatch.setattr(verifier, "VERIFIER_UID", os.getuid())
    token_file = tmp_path / "token"
    token_file.write_text("github_pat_original\n")
    token_file.chmod(0o400)
    assert verifier.read_token(token_file) == "github_pat_original"
    token_file.chmod(0o644)
    with pytest.raises(app.QualificationError, match="permissions"):
        verifier.read_token(token_file)
    token_file.write_text("github_pat_rotated\n")
    token_file.chmod(0o400)
    assert verifier.read_token(token_file) == "github_pat_rotated"
    token_file.rename(tmp_path / "rotated")
    token_file.symlink_to(tmp_path / "rotated")
    with pytest.raises(OSError):
        verifier.read_token(token_file)
