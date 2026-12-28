"""Test-only agy process. All receipts and synchronization live in a private directory."""

import json
import os
import sys
import time
from pathlib import Path


def wait_for_release(root: Path, prompt: str) -> None:
    receipt = root / f"pending-{prompt}"
    receipt.write_text(str(os.getpid()), encoding="utf-8")
    receipt.replace(root / f"ready-{prompt}")
    deadline = time.monotonic() + 20
    while not (root / f"release-{prompt}").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Test did not release the held invocation")
        time.sleep(0.01)


def main() -> int:
    root = Path(os.environ["AGY_TEST_ROOT"])
    scenario = os.environ.get("AGY_TEST_SCENARIO")
    if scenario == "early":
        print("Authentication required. Run agy login.", file=sys.stderr)
        return 9
    stdin = sys.stdin.buffer.read().decode()
    prompt = json.loads(stdin)["message"]["content"]
    receipt = {
        "argv": sys.argv[1:],
        "stdin": stdin,
        "prompt": prompt,
        "cwd": str(Path.cwd()),
        "agent_env": os.environ.get("AGY_TEST_AGENT"),
        "pid": os.getpid(),
    }
    with (root / "calls.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(receipt) + "\n")
    if scenario == "hold":
        wait_for_release(root, prompt)
    if scenario == "bad-json":
        print("unstructured text")
        return 0
    emit_activity(scenario)
    if scenario == "missing-quota" and not (root / "attempted").exists():
        (root / "attempted").touch()
        print("quota reached", file=sys.stderr)
        return 0
    if scenario and scenario.startswith("zero-"):
        emit_result(root, scenario.removeprefix("zero-"), prompt)
        return 0
    return emit_result(root, scenario, prompt)


def emit_activity(scenario: str | None) -> None:
    print(json.dumps({"event": "init", "init": {}}))
    print(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "text_delta": "quota reached in tool output",
                    "step_type": "tool",
                    "usage": {"input_tokens": 50},
                },
            }
        ),
        flush=True,
    )
    print("permission denied warning", file=sys.stderr)
    if scenario == "flood":
        for index in range(400):
            print(json.dumps({"event": "step_update", "text_delta": "x" * 500}))
            print(index, "y" * 500, file=sys.stderr)
        print("stderr complete", file=sys.stderr)


def emit_result(root: Path, scenario: str | None, prompt: str) -> int:
    response = f"Answer {prompt}\r\n" if scenario == "hold" else "Completed review.\r\n"
    if scenario == "findings":
        response += "<!-- findings -->\n- Check the run logs.\n<!-- /findings -->\n"
    if "You are acting only as a reviewer." in prompt:
        response = os.environ["AGY_TEST_REVIEW"]
    result = {
        "status": "SUCCESS",
        "response": response,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 4,
            "thinking_tokens": 2,
            "cache_read_tokens": 3,
            "total_tokens": 14,
        },
    }
    code = 0
    if scenario in ("retry", "quota") and not (root / "attempted").exists():
        (root / "attempted").touch()
        result.update(
            status="ERROR",
            error="quota reached" if scenario == "quota" else "transient",
        )
        code = 7
    elif scenario == "blank-quota" and not (root / "attempted").exists():
        (root / "attempted").touch()
        result["response"] = " "
        print("quota reached", file=sys.stderr)
    elif scenario == "partial":
        result.update(finished_reason="interrupted")
    elif scenario == "failed":
        result.update(status="ERROR", error="Invalid model or effort")
        code = 1
    elif scenario == "auth":
        result.update(status="ERROR", error="Authentication required. Run agy login.")
        code = 1
    elif scenario == "nonzero":
        code = 3
    print(json.dumps({"event": "result", "result": result}))
    return code


if __name__ == "__main__":
    sys.exit(main())
