from unittest.mock import Mock

from emuru.projects import github_app
from emuru.projects.repository_publication import Publisher


def test_lost_create_response_fences_name_across_restart(tmp_path):
    remote = Mock()

    def lose_response(name, private, claim, record):
        claim()
        raise OSError("connection lost")

    remote.create.side_effect = lose_response
    request = {"name": "Lantern", "private": True, "identifier": "a" * 32}
    report = Publisher(tmp_path, remote).create(**request)
    assert report == {
        "status": "uncertain",
        "repository": f"{github_app.OWNER}/Lantern",
    }

    restarted = Publisher(tmp_path, remote)
    assert restarted.create(**request) == report
    assert (
        restarted.create(**(request | {"name": "lantern", "identifier": "b" * 32}))[
            "status"
        ]
        == "uncertain"
    )
    assert restarted.creation_status("lantern") == report
    assert remote.create.call_count == 1
    remote.verify_created.assert_not_called()


def test_create_receipt_verifies_only_returned_repository_id(tmp_path):
    remote = Mock()

    def create(name, private, claim, record):
        assert (name, private) == ("Lantern", True)
        claim()
        record(1234)
        raise OSError("token revocation response lost")

    remote.create.side_effect = create
    remote.verify_created.side_effect = github_app.QualificationError("not selected")
    publisher = Publisher(tmp_path, remote)
    report = publisher.create("Lantern", True, "a" * 32)
    assert report["status"] == "selection_required"
    assert report["repository_id"] == 1234
    remote.verify_created.assert_called_once_with("Lantern", 1234)

    remote.verify_created.side_effect = None
    report = Publisher(tmp_path, remote).creation_status("lantern")
    assert report["status"] == "created"
    assert remote.create.call_count == 1


def test_creation_collision_never_adopts_repository(tmp_path):
    remote = Mock()

    def collide(name, private, claim, record):
        claim()
        raise github_app.APIStatusError("POST", "/user/repos", 422)

    remote.create.side_effect = collide
    publisher = Publisher(tmp_path, remote)
    assert publisher.create("Lantern", True, "a" * 32)["status"] == "rejected"
    assert publisher.creation_status("Lantern")["status"] == "rejected"
    assert publisher.create("lantern", False, "b" * 32)["status"] == "rejected"
    assert remote.create.call_count == 1
    remote.verify_created.assert_not_called()


def test_confirmed_creations_keep_independent_identities_across_restart(tmp_path):
    remote = Mock()
    identities = {"Lantern": 1234, "Beacon": 5678}

    def create(name, private, claim, record):
        claim()
        record(identities[name])

    remote.create.side_effect = create
    for name, approval in (("Lantern", "a" * 32), ("Beacon", "b" * 32)):
        report = Publisher(tmp_path, remote).create(name, True, approval)
        assert report["repository_id"] == identities[name]

    restarted = Publisher(tmp_path, remote)
    for name, repository_id in identities.items():
        assert restarted.creation_status(name)["repository_id"] == repository_id
    assert remote.create.call_count == 2
