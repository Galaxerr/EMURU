"""The coding check boundary exposes fixed, resource-confined execution only."""

import sys
from pathlib import Path

import pytest

from emuru.projects.coder_sandbox import bounded_process

ROOT = Path(__file__).resolve().parents[1]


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


def test_candidate_cannot_bypass_check_ids_by_executing_a_shell():
    result = bounded_process(
        [
            sys.executable,
            "-c",
            (
                "from emuru.projects.coder_sandbox import install_exec_guard; "
                "import os; install_exec_guard();\n"
                "try: os.execve('/bin/sh',['sh','-c','exit 0'],{})\n"
                "except PermissionError: print('blocked')\n"
            ),
        ],
        b"",
        2,
        1024,
    )
    assert result["exit_code"] == 0 and result["stdout"] == "blocked\n"
