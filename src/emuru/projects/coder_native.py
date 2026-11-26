"""Validate historical coder tool calls while reopening retained evidence."""

import json

ENDPOINT = "http://litellm:4000/v1"
MAX_LINE = 2 * 1024 * 1024
TOOLSET = "emuru_coder"
SCHEMAS = {
    "coder_read": {"path": {"type": "string"}},
    "coder_write": {
        "path": {"type": "string"},
        "content": {"type": "string"},
        # Pinned native schema sanitizer uses this nullable representation.
        "expected_sha256": {"type": "string", "nullable": True},
    },
    "coder_check": {"check_id": {"type": "string", "enum": ["python_unittest"]}},
}


def validate_call(name, arguments):
    if name not in SCHEMAS or not isinstance(arguments, dict):
        raise ValueError("coder_tool_refused")
    if set(arguments) != set(SCHEMAS[name]):
        raise ValueError("coder_arguments_refused")
    for key, value in arguments.items():
        if value is None and name == "coder_write" and key == "expected_sha256":
            continue
        if not isinstance(value, str):
            raise TypeError("coder_arguments_refused")
    if name == "coder_check" and arguments["check_id"] != "python_unittest":
        raise ValueError("coder_check_refused")
    if len(json.dumps(arguments).encode()) > MAX_LINE - 1024:
        raise ValueError("coder_rpc_overflow")
