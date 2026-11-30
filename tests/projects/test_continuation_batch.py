"""Approved operator/command seams for bounded continuation authority."""

import pytest

from emuru.projects import continuation_batch as batch
from emuru.projects.coder.coder_scope import LIMITS


@pytest.mark.parametrize(
    "tasks,scout,seconds,runs,artifacts",
    [
        (1, 0, 1800, 2, 17 * 1024**2),
        (1, 1, 1920, 2, 17 * 1024**2 + 65536),
        (2, 0, 3600, 4, 34 * 1024**2),
        (3, 0, 5400, 6, 51 * 1024**2),
        (2, 1, 3720, 4, 34 * 1024**2 + 65536),
        (3, 1, 5520, 6, 51 * 1024**2 + 65536),
    ],
)
def test_continuation_batch_spec_arithmetic(tasks, scout, seconds, runs, artifacts):
    value = batch.additional([{"attempts": 2, "limits": LIMITS}] * tasks, scout)
    assert value == {
        "coder_runs": runs,
        "reviewer_runs": runs,
        "scout_runs": scout,
        "active_seconds": seconds,
        "coder_iterations": 12 * runs,
        "reviewer_iterations": 4 * runs,
        "checks": 4 * runs,
        "output_bytes": 320 * 1024 * runs,
        "artifact_bytes": artifacts,
    }
