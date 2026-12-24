"""Synthetic Codex JSON Lines and final message for the CLI wiring test."""

import json
import sys
from pathlib import Path

prompt = sys.stdin.read()
answer = Path(sys.argv[1])
mode = sys.argv[2]
if answer.exists():
    answer.with_suffix(".prompt").write_bytes(prompt.encode())
target = "tests/test_memory.py::test_prerequisites"
checks = [
    (f"{target}[private-parameter]", 40, 16),
    (target, 48 if mode == "broad" else 1, 0),
]
if mode == "overflow":
    prefix = " ".join(f"tests/test_other.py::test_{i}" for i in range(8))
    checks.append((f"{prefix} {target}", 8, 1))
for selectors, passed, failed in checks:
    output = f"{failed} failed, " if failed else ""
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": f"pytest {selectors}",
                    "aggregated_output": f"private-diagnostic\n{output}{passed} passed in 1.1s",
                    "exit_code": int(bool(failed)),
                    "status": "failed" if failed else "completed",
                },
            }
        )
    )
if mode == "broad" and not answer.exists():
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
    answer.read_bytes()
    if answer.exists()
    else b"Corrected prerequisite validation. Ran test_prerequisites."
)
