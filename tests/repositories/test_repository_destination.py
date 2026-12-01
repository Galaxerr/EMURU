import pytest

from emuru.projects import repository_destination as destination
from emuru.projects.scout import git


@pytest.mark.parametrize("mode", ["git", "directory"])
def test_fresh_destination_has_immutable_readme(tmp_path, mode):
    path = tmp_path / "api"
    source = destination.initialize(tmp_path, path, "api", mode, "a" * 32)
    assert (path / ".git").exists() == (mode == "git")
    assert git(source, "show", "HEAD:README.md") == b"# api\n"
    (path / "README.md").write_text("later owner change")
    assert git(source, "show", "HEAD:README.md") == b"# api\n"
    with pytest.raises(FileExistsError):
        destination.initialize(tmp_path, path, "api", mode, "b" * 32)


def test_choice_survives_interrupted_publish(tmp_path, monkeypatch):
    path = tmp_path / "api"
    request = "a" * 32

    def interrupted_rename(*_args, **_kwargs):
        raise RuntimeError("interrupted before publish")

    with monkeypatch.context() as patch:
        patch.setattr(destination, "_publish_note", interrupted_rename)
        with pytest.raises(RuntimeError, match="interrupted before publish"):
            destination.initialize(tmp_path, path, "api", "git", request)

    assert not path.exists()
    receipt = destination.read_choice(tmp_path, "api")
    with pytest.raises(ValueError, match="already recorded as git"):
        destination.initialize(tmp_path, path, "api", "directory", request)
    destination.initialize(tmp_path, path, "api", "git", request)
    assert git(path, "rev-parse", "HEAD").decode().strip() == receipt["baseline"]
