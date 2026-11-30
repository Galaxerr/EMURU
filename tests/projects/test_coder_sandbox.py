"""The coding check boundary exposes fixed, resource-confined execution only."""

import sys

import pytest

from emuru.projects.process_limits import bounded_process


def test_process_output_is_stopped_at_the_limit():
    with pytest.raises(ValueError, match="output"):
        bounded_process(
            [sys.executable, "-c", "import sys; sys.stdout.write('x'*1000000)"],
            b"",
            2,
            1024,
        )


def test_process_deadline_stops_a_hung_command():
    with pytest.raises(TimeoutError):
        bounded_process(
            [sys.executable, "-c", "import time; time.sleep(5)"], b"", 0.1, 1024
        )


def test_process_records_real_exit_and_both_streams():
    result = bounded_process(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err',file=sys.stderr); sys.exit(7)",
        ],
        b"",
        2,
        1024,
    )
    assert result == {"exit_code": 7, "stdout": "out\n", "stderr": "err\n"}
