"""Validate trusted enrolled repository check contracts."""

import re

from emuru.projects.scout import encoded, selected_path


def valid_contract(contract):
    return (
        type(contract) is dict
        and set(contract) == {"path", "function", "cases"}
        and isinstance(contract["path"], str)
        and isinstance(contract["function"], str)
        and re.fullmatch(r"[a-zA-Z][a-zA-Z_0-9]{0,63}", contract["function"])
        and type(contract["cases"]) is list
        and 1 <= len(contract["cases"]) <= 32
        and all(
            type(case) is dict
            and set(case) == {"args", "expected"}
            and type(case["args"]) is list
            and len(case["args"]) <= 8
            for case in contract["cases"]
        )
        and len(encoded(contract)) <= 8192
        and selected_path(contract["path"])
    )
