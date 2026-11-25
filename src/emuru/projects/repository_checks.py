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


def check_evidence(contract, observed):
    return (
        type(observed) is dict
        and set(observed) == {"returned"}
        and type(observed["returned"]) is list
        and len(observed["returned"]) == len(contract["cases"])
        and all(
            encoded(actual) == encoded(case["expected"])
            for actual, case in zip(
                observed["returned"], contract["cases"], strict=True
            )
        )
    )


def acceptance(files, contract):
    from pydantic_monty import Monty

    if not valid_contract(contract):
        raise ValueError("Invalid repository check contract.")
    outputs = []
    for case in contract["cases"]:
        with (
            Monty() as pool,
            pool.checkout(
                limits={"max_memory": 32_000_000, "max_feed_duration_secs": 2.0}
            ) as session,
        ):
            args = {f"emuru_arg_{i}": arg for i, arg in enumerate(case["args"])}
            session.feed_run(files[contract["path"]], print_callback=lambda *_: None)
            outputs.append(
                session.feed_run(
                    f"{contract['function']}({', '.join(args)})",
                    inputs=args,
                    print_callback=lambda *_: None,
                )
            )
    return {"returned": outputs}


def main():
    import json
    import sys

    request = json.load(sys.stdin)
    contract = request["contract"]
    if not valid_contract(contract):
        raise ValueError("Invalid repository check contract.")
    result = acceptance({contract["path"]: request["source"]}, contract)
    if not check_evidence(contract, result):
        raise SystemExit(1)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
