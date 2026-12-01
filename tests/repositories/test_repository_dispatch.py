"""Exercise the trusted dispatch boundary independently of Hermes transport."""

from contextlib import contextmanager

import pytest

from emuru.projects.coder import coder_dispatch as dispatch
from emuru.projects.scout import digest

BEFORE = {"app.py": "def total():\n    return 1\n", "context.py": ""}
AFTER = BEFORE | {"app.py": "def total():\n    return 2\n"}
CONTRACTS = {
    "unit": {
        "path": "app.py",
        "function": "total",
        "cases": [{"args": [], "expected": 2}],
    }
}
SCOPE = {
    "read": list(BEFORE),
    "write": ["app.py"],
    "create": [],
    "providers": ["ollama"],
}
CHECK = {"check": "unit", "files": AFTER}
PASS = {"exit": 0, "cases": {"returned": [2]}}
FINAL = {"files": AFTER}


class Wire:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.sent = []

    def receive(self):
        return next(self.messages)

    def send(self, value):
        self.sent.append(value)


@pytest.fixture
def attempt():
    class Journal:
        @contextmanager
        def effect(self, *_):
            yield

        def observe(self, *_):
            pass

    @contextmanager
    def verify(contract, source, _deadline):
        assert contract == CONTRACTS["unit"]
        assert source == AFTER["app.py"]
        yield lambda: PASS

    return dispatch.Attempt(
        Journal(),
        {
            "attempt": "a" * 32,
            "deadline_ns": 1,
            "head": "b" * 40,
            "intent": {"goal": "Fix total"},
            "scope": SCOPE,
            "limits": {"model_iterations": 5, "checks": 1, "output_bytes": 4096},
        },
        "grant",
        None,
        verify,
    )


def test_candidate_requires_actual_check_for_the_reviewed_bytes(attempt):
    wire = Wire([CHECK, FINAL])
    evidence, final = attempt.edit(wire, BEFORE, CONTRACTS, "")
    assert final == AFTER
    assert evidence["candidate"] == digest(AFTER)
    assert evidence["checks"]["unit"]["exit"] == 0
    assert evidence["changed"] == ["app.py"]
    assert "+    return 2" in evidence["patch"]
    assert attempt.checks == 0
    assert wire.sent[1:] == [{"checked": PASS}]


@pytest.mark.parametrize(
    ("messages", "reason"),
    [
        ([FINAL], "lacks passing checks"),
        (
            [CHECK, {"files": AFTER | {"app.py": "different bytes"}}],
            "lacks passing checks",
        ),
        ([CHECK, CHECK], "outside grant or budget"),
        ([{"check": "other", "files": AFTER}], "outside grant or budget"),
        ([{"files": AFTER | {"context.py": "widened"}}], "authorized change"),
        ([{"files": AFTER | {"/owner/checkout/app.py": "apply"}}], "authorized change"),
    ],
)
def test_dispatch_rejects_unproven_or_unauthorized_effects(attempt, messages, reason):
    with pytest.raises(ValueError, match=reason):
        attempt.edit(Wire(messages), BEFORE, CONTRACTS, "")


def test_gateway_rejects_provider_disclosure_before_connect(monkeypatch):
    monkeypatch.setenv("EMURU_CONTAINER_ROUTE", "/test/route")
    monkeypatch.setattr(
        dispatch, "read_route", lambda _: {"primary": {"provider": "groq"}}
    )
    with (
        pytest.raises(ValueError, match="provider changed"),
        dispatch.gateway({}, "ollama", 1),
    ):
        pytest.fail("Mismatched route opened a request")


def test_exhausted_model_budget_never_calls_gateway(attempt):
    attempt.models = 1
    with pytest.raises(ValueError, match="model budget"):
        attempt.infer({}, editing=True)


def test_review_cannot_accept_a_substituted_candidate(attempt):
    @contextmanager
    def complete(*_):
        yield lambda: {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"accepted":true,"reason":"ok","candidate":"other"}'
                    },
                }
            ]
        }

    attempt.complete = complete
    with pytest.raises(ValueError, match="Invalid independent repository review"):
        attempt.review({"candidate": digest(AFTER)})


def test_failed_independent_check_cannot_complete(attempt):
    @contextmanager
    def verify(*_):
        yield lambda: {"exit": 1, "cases": None}

    attempt.verify = verify
    with pytest.raises(ValueError, match="lacks passing checks"):
        attempt.edit(Wire([CHECK, FINAL]), BEFORE, CONTRACTS, "")


def test_patch_applies_to_exact_bytes_including_new_empty_files(tmp_path):
    import subprocess

    original = b"one\r\ntwo\rthree\r\n"
    revised = b"one\r\nfour\rfive\r\n"
    path = tmp_path / "app.py"
    path.write_bytes(original)
    from emuru.projects.coder.coder_scope import source_diff

    patch = source_diff({"app.py": original}, {"app.py": revised, "empty": b""})
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=tmp_path,
        input=patch.encode(),
        check=True,
    )
    assert path.read_bytes() == revised
    assert (tmp_path / "empty").read_bytes() == b""
