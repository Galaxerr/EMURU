from pathlib import Path

import yaml


def test_restricted_coder_is_opt_in_and_has_no_owner_inputs():
    root = Path(__file__).resolve().parents[1] / "infra" / "docker"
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
