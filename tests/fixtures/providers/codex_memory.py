"""Emit the same Codex answer regardless of command activity."""

import json
import sys
from pathlib import Path

prompt = sys.stdin.read()
answer = Path(sys.argv[1])
mode = sys.argv[2]
if answer.exists():
    answer.with_suffix(".prompt").write_bytes(prompt.encode())
elif mode != "silent":
    failed = mode == "failed"
    target = "test_renamed" if mode == "renamed" else "test_prerequisites"
    status = "failed" if failed else "passed"
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": f"pytest tests/test_memory.py::{target}",
                    "aggregated_output": f"private-diagnostic\n1 {status} in 1.1s",
                    "exit_code": int(bool(failed)),
                    "status": "failed" if failed else "completed",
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
    else b"Emphasis hid prerequisites until we switched to visible Markdown text."
)
