"""Build disposable Git inputs for historical receipt reader tests."""

import uuid
from pathlib import Path

from emuru.projects.coder.coder_scope import LIMITS
from emuru.projects.coder.history.coder_history import CASES
from emuru.projects.scout import digest, git


def catalogue_digest():
    """Identity of the retired check runner recorded in historical grants."""
    return digest(
        {
            "schema": 1,
            "check": "python_unittest",
            "cases": CASES,
            "runner": "883dd2855d809064e9ea2d01cde2f3c057289d50b74050a11a8fde127a331fb4",
            "callable": "sum_prices.py:sum_prices",
            "developer_pattern": "test_*.py",
        }
    )


def qualification_fixture(folder):
    """Create only a new synthetic repository; no production note/receipt is used."""
    import subprocess

    folder = Path(folder)
    folder.mkdir(mode=0o700)
    repo = folder / "repository"
    repo.mkdir(mode=0o700)
    (repo / "sum_prices.py").write_text("def sum_prices(prices):\n    return 0\n")
    (repo / "test_sum_prices.py").write_text(
        "import unittest\nfrom sum_prices import sum_prices\n\n"
        "class Prices(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(sum_prices([1,2,3]),6)\n"
    )
    for args in (
        ["init", "-q"],
        ["add", "sum_prices.py", "test_sum_prices.py"],
        [
            "-c",
            "user.name=Synthetic",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "qualification baseline",
        ],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    grant = {
        "schema": 1,
        "grant_id": uuid.uuid4().hex,
        "owner": 42,
        "bot": 7,
        "vault": "a" * 64,
        "project": "b" * 64,
        "proposal": "c" * 32,
        "approval": "d" * 64,
        "revision": "e" * 64,
        "task": "t_123abc",
        "task_digest": digest({"fixture": "sum_prices", "cases": CASES}),
        "repository": "coder-qualification",
        "path": str(repo),
        "baseline": git(repo, "rev-parse", "HEAD").decode().strip(),
        "read_files": ["sum_prices.py", "test_sum_prices.py"],
        "write_files": ["sum_prices.py"],
        "create_files": [],
        "check_ids": ["python_unittest"],
        "catalogue": catalogue_digest(),
        "network": "none",
        "limits": dict(LIMITS),
    }
    return repo, grant


def historical_attempt(home, grant):
    from emuru.projects.coder.history import coder_history as coder_board
    from emuru.projects.coder.history import coder_review as reviewer
    from emuru.projects.scout import encoded
    from emuru.vault.mutations import _write_new

    folder = coder_board.attempt_path(home, grant)
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    _write_new(folder, "grant.json", encoded(grant))
    _write_new(
        folder,
        "intent.json",
        encoded(
            {
                "schema": 1,
                "task": grant["task"],
                "grant_sha256": digest(grant),
                "phase": "intent",
            }
        ),
    )
    if grant["schema"] == 2:
        _write_new(
            folder,
            "loop.json",
            encoded({"schema": 1, **reviewer._reservation(folder, grant)}),
        )
    return folder
