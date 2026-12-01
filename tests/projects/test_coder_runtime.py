"""Qualification authority belongs to observed checks and bytes, never prose."""

from emuru.projects.coder.history.coder_history import _accepted


def test_native_summary_is_never_test_completion_evidence():
    summary_only = {
        "success": True,
        "case_count": 5,
        "cases": [],
        "developer_tests": {
            "exit_code": 0,
            "stdout": "Ran 5 tests\\nOK\\n",
            "completion_verified": False,
        },
    }
    assert not _accepted(summary_only)
