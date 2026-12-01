import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose unavailable")
@pytest.mark.parametrize(
    "coder, publisher", [(False, False), (True, False), (False, True), (True, True)]
)
def test_optional_sidecars_scope_mounts_and_credentials(tmp_path, coder, publisher):
    path = os.environ["PATH"]
    if subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    ).returncode:
        pytest.skip("Docker Compose unavailable")
    directory = ROOT / "infra/docker"
    command = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "--profile",
        "agent",
        "-f",
        str(directory / "compose.yaml"),
    ]
    env = {
        "PATH": path,
        "EMURU_UID": "1234",
        "EMURU_GID": "1234",
        "EMURU_TELEGRAM_OWNER_ID": "42",
    }
    inputs = [
        "PROFILE",
        "STATE",
        "RUNTIME",
        "VAULT",
        "ROUTE",
        "GATEWAY_CONFIG",
        "OLLAMA_STATE",
        "GATEWAY_KEY_FILE",
        "OLLAMA_API_KEY_FILE",
        "GEMINI_API_KEY_FILE",
        "OPENAI_API_KEY_FILE",
    ]
    if coder:
        command.extend(
            [
                "--profile",
                "restricted-coder",
                "-f",
                str(directory / "repository-dispatch.compose.yaml"),
            ]
        )
        env["EMURU_REPOSITORY_PROVIDER"] = "approved"
        inputs.append("REPOSITORY_SOCKET_DIR")
    if publisher:
        command.extend(["-f", str(directory / "publication.compose.yaml")])
        env.update(
            EMURU_PUBLICATION_REPOSITORY="fixture",
            EMURU_PUBLICATION_GITHUB_REPOSITORY="example/fixture",
            EMURU_PUBLICATION_GITHUB_REPOSITORY_ID="42",
        )
        inputs.extend(
            (
                "PUBLICATION_SOCKET_DIR",
                "PUBLICATION_STATE_DIR",
                "PUBLICATION_KEY_PARENT",
            )
        )
    env.update({f"EMURU_{name}": str(tmp_path / name) for name in inputs})
    services = json.loads(
        subprocess.check_output([*command, "config", "--format", "json"], env=env)
    )["services"]
    assert set(services) == {"emuru", "litellm", "ollama"} | (
        {"restricted-coder"} if coder else set()
    ) | ({"publication"} if publisher else set())
    owner = services["emuru"]
    owner_mounts = {mount["target"]: mount for mount in owner["volumes"]}
    assert ("/run/emuru-coder" in owner_mounts) is coder
    assert ("/run/emuru-publication" in owner_mounts) is publisher
    assert [secret["source"] for secret in owner["secrets"]] == ["emuru_gateway_key"]
    if coder:
        service = services["restricted-coder"]
        assert service["profiles"] == ["restricted-coder"]
        assert service["user"] == "20001:20001"
        assert service["network_mode"] == service["ipc"] == "none"
        assert service["read_only"] and service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
        assert not {"secrets", "env_file", "depends_on", "pid"} & service.keys()
        (mount,) = service["volumes"]
        assert mount["target"] == "/run/emuru-coder"
        assert mount["source"] == env["EMURU_REPOSITORY_SOCKET_DIR"]
        assert mount["bind"]["create_host_path"] is False
        assert owner_mounts[mount["target"]] == mount | {"read_only": True}
        assert owner["depends_on"]["restricted-coder"]["condition"] == "service_healthy"
    if publisher:
        service = services["publication"]
        assert service["user"] == "20002:20002"
        assert set(service["networks"]) == {"publication-egress"}
        mounts = {mount["target"]: mount for mount in service["volumes"]}
        assert set(mounts) == {
            "/run/emuru-publication",
            "/var/lib/emuru-publication",
            "/etc/emuru",
        }
        assert mounts["/etc/emuru"]["read_only"]
        assert "/etc/emuru" not in owner_mounts
        assert owner_mounts["/run/emuru-publication"] == mounts[
            "/run/emuru-publication"
        ] | {"read_only": True}
        assert owner["depends_on"]["publication"]["condition"] == "service_healthy"
