"""One fresh owner grant, exact parent lineage, no automatic replay."""

import pytest
from historical_coder_case import qualification_fixture

from emuru.projects.coder.coder_scope import validate_grant


def test_rework_grant_requires_complete_explicit_parent_authority(tmp_path):
    from emuru.projects.coder.history import coder_review as reviewer

    _, original = qualification_fixture(tmp_path / "fixture")
    grant = {
        **original,
        "schema": 3,
        "review": reviewer.authority(),
        "rework": {
            "schema": 1,
            "loop": "a" * 32,
            "grant_sha256": "b" * 64,
            "evidence_sha256": "c" * 64,
            "receipt_sha256": "d" * 64,
            "findings_sha256": "e" * 64,
            "final_sha256": "f" * 64,
            "coder_run": 1,
            "reviewer_run": 2,
        },
    }
    assert validate_grant(grant) == grant
    for update in (
        {"loop": grant["grant_id"]},
        {"coder_run": True},
        {"reviewer_run": 1},
        {"schema": 999},
        {"final_sha256": "../escape"},
    ):
        with pytest.raises(ValueError):
            validate_grant({**grant, "rework": {**grant["rework"], **update}})
    with pytest.raises(ValueError):
        validate_grant({k: v for k, v in grant.items() if k != "rework"})


@pytest.mark.parametrize(
    "quantity,ceiling",
    [
        ("coder_runs", 2),
        ("reviewer_runs", 2),
        ("active_seconds", 1800),
        ("coder_iterations", 24),
        ("reviewer_iterations", 8),
        ("checks", 8),
        ("output_bytes", 655360),
    ],
)
def test_aggregate_ceiling_accepts_limit_refuses_one_over(quantity, ceiling):
    from emuru.projects.coder.history.coder_rework import bounded

    total = {
        "coder_runs": 2,
        "reviewer_runs": 2,
        "active_seconds": 1800,
        "coder_iterations": 24,
        "reviewer_iterations": 8,
        "checks": 8,
        "output_bytes": 655360,
    }
    assert bounded(total)[quantity] == ceiling
    with pytest.raises(ValueError):
        bounded({**total, quantity: ceiling + 1})
    with pytest.raises(ValueError):
        bounded({**total, quantity: None})
