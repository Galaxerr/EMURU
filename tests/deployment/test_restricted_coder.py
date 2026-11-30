from pathlib import Path

import yaml


def test_restricted_coder_is_opt_in_and_has_no_owner_inputs():
    root = Path(__file__).resolve().parents[2] / "infra" / "docker"
    base = yaml.safe_load((root / "compose.yaml").read_text())
    assert "restricted-coder" not in base["services"]
    service = yaml.safe_load((root / "restricted-coder.compose.yaml").read_text())[
        "services"
    ]["restricted-coder"]
    assert service["profiles"] == ["restricted-coder"]
    assert service["user"] == "20001:20001"
    assert service["network_mode"] == "none"
    assert service["read_only"]
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["ipc"] == "none"
    assert not {"volumes", "secrets", "env_file", "depends_on", "pid"} & service.keys()


def test_repository_dispatch_adds_only_the_shared_socket_mount():
    root = Path(__file__).resolve().parents[2] / "infra" / "docker"
    overlay = yaml.safe_load((root / "repository-dispatch.compose.yaml").read_text())[
        "services"
    ]
    coder = overlay["restricted-coder"]
    assert set(coder) == {"entrypoint", "environment", "volumes", "healthcheck"}
    assert set(coder["environment"]) == {
        "EMURU_REPOSITORY_OWNER_UID",
        "EMURU_REPOSITORY_OWNER_GID",
    }
    (mount,) = coder["volumes"]
    assert mount == {
        "type": "bind",
        "source": "${EMURU_REPOSITORY_SOCKET_DIR:?}",
        "target": "/run/emuru-coder",
        "bind": {"create_host_path": False},
    }
    assert overlay["emuru"]["volumes"] == [mount | {"read_only": True}]
