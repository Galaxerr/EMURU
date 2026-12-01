import json

import pytest
from project_fixtures import (  # noqa: F401
    ROOT,
    controls,
    enrollment,
    registered_scout,
    scout_enrollment,
)
from telegram_helpers import update
from vault_helpers import create_vault

from emuru.telegram.queue import TelegramQueue, load_telegram_settings
from emuru.vault import mutations as m


@pytest.fixture
def proposal_scope(tmp_path):
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    for name, data in {
        "vault-target.json": {"mode": "real", "vault_path": str(vault)},
        "mutation-policy.json": {
            "enabled": True,
            "roots": ["10_Projects"],
            "vault_path": str(vault),
        },
    }.items():
        path = home / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)
    queue = TelegramQueue(
        home / "emuru-telegram/queue.sqlite3",
        load_telegram_settings(ROOT / "infra/hermes/telegram-settings.json"),
        42,
        clock=lambda: 100000,
    )
    queue.stage(7, [update(1, "create")])
    queue.claim(7)
    request, _ = m.begin_request(home, vault, 42, 7, 1, "create")
    m.activate_request(home, request, queue.path, 7, 1)
    yield home, vault, queue, request
    queue.close()
