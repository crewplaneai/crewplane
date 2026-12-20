"""Synthetic Codex JSON Lines and final message for the CLI wiring test."""

import json
import sys
from pathlib import Path

sys.stdin.read()
answer = Path(sys.argv[1])
for passed, failed in [(40, 16), (48, 0)]:
    output = f"{failed} failed, " if failed else ""
    parameter = "[private-parameter]" if failed else ""
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": f"pytest tests/test_memory.py::test_prerequisites{parameter}",
                    "aggregated_output": f"private-diagnostic\n{output}{passed} passed in 1.1s",
                    "exit_code": int(bool(failed)),
                    "status": "failed" if failed else "completed",
                },
            }
        )
    )
if not answer.exists():
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "pytest tests/test_private.py",
                    "status": "declined",
                    "aggregated_output": "private-diagnostic",
                },
            }
        )
    )
print(
    json.dumps(
        {"type": "turn.completed", "usage": {"input_tokens": 21, "output_tokens": 9}}
    )
)
Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_bytes(
    answer.read_bytes() if answer.exists() else b"Corrected prerequisite validation."
)
