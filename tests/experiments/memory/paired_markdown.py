"""Run bounded, independent coding, review and extraction trials on synthetic inputs."""

import argparse
import ast
import hashlib
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from crewplane.core.memory.candidates import parse_candidates

HERE = Path(__file__).parent
SYSTEM = "Complete the synthetic task using the supplied project context. Respond directly. Tools are unavailable."


def call(prompt, policy):
    cmd = [
        "codex",
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--json",
        "--model",
        policy["model"],
        "-c",
        "model_reasoning_effort=" + policy["reasoning_effort"],
        "-c",
        "web_search=disabled",
        "-c",
        "project_doc_max_bytes=0",
        "--disable",
        "shell_tool",
        "--disable",
        "plugins",
        "--disable",
        "apps",
        "--disable",
        "multi_agent",
        "-",
    ]
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as root:
        result = subprocess.run(
            cmd,
            input=SYSTEM + "\n\n" + prompt,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=policy["timeout_seconds"],
        )
    events = [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]
    if result.returncode:
        reason = next(
            (
                e.get("message", e["type"])
                for e in reversed(events)
                if e["type"] in {"error", "turn.failed"}
            ),
            "CLI failed",
        )
        raise RuntimeError(f"Provider exited {result.returncode}: {reason}")
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    replies = [i["text"] for i in items if i["type"] == "agent_message"]
    usage = next(e["usage"] for e in events if e["type"] == "turn.completed")
    return dict(
        response=replies[-1],
        seconds=time.monotonic() - start,
        usage=usage,
        reported_cost_usd=None,
        turns=1,
        tool_calls=sum(i["type"] not in {"agent_message", "reasoning"} for i in items),
    )


def grade(task, answer):
    text = re.sub(r"^\s*```(?:python|json)?\s*\n|\n```\s*$", "", answer.strip())
    if task["name"] == "review":
        try:
            values = json.loads(text)
            if not isinstance(values, list) or any(type(n) is not int for n in values):
                raise ValueError
            lines = set(values)
        except (ValueError, TypeError):
            return {"success": False, "invalid_response": True}
        expected = set(task["expected"])
        return dict(
            success=lines == expected,
            false_positives=sorted(lines - expected),
            missed=sorted(expected - lines),
        )
    try:
        tree = ast.parse(text)
        (fn,) = tree.body
        allowed = (
            ast.Module,
            ast.FunctionDef,
            ast.arguments,
            ast.arg,
            ast.If,
            ast.IfExp,
            ast.Compare,
            ast.Eq,
            ast.Return,
            ast.Constant,
            ast.Name,
            ast.Load,
        )
        if (
            not isinstance(fn, ast.FunctionDef)
            or fn.name != "migrate_batch_size"
            or len(text) > 2500
            or any(not isinstance(node, allowed) for node in ast.walk(tree))
        ):
            raise ValueError
        namespace = {"__builtins__": {}}
        exec(compile(tree, "<synthetic trial>", "exec"), namespace)
        failures = [
            int(v)
            for v, n in task["expected"].items()
            if namespace[fn.name](int(v)) != n
        ]
        return dict(
            success=not failures,
            failed_cases=failures,
            unnecessary_behavior_changes=len(set(failures) - {2}),
        )
    except (TypeError, ValueError, SyntaxError, NameError):
        return dict(success=False, invalid_response=True)


def run(policy, comparison, output):
    baseline = comparison.get("baseline")
    if baseline != policy["baseline"]:
        raise ValueError(
            "The paired trials require the declared record-overlap baseline."
        )
    measurement = comparison["measurements"][-1]
    rows = measurement["variants"]
    records = []
    results = dict(
        baseline=baseline,
        phase=measurement["phase"],
        model=policy["model"],
        trials=records,
    )
    for repetition in range(policy["repetitions"]):
        for task in policy["tasks"]:
            modes = policy["conditions"]
            for mode in modes if repetition % 2 == 0 else reversed(modes):
                [example] = [r for r in rows[mode] if r["query"] == task["query"]]
                context = example["rendered"]
                answer = call(task["request"] + context, policy)
                records.append(
                    dict(
                        repetition=repetition,
                        task=task["name"],
                        mode=mode,
                        context_sha256=hashlib.sha256(context.encode()).hexdigest(),
                        **answer,
                        **grade(task, answer["response"]),
                    )
                )
                output.write_text(json.dumps(results, indent=2) + "\n")
        spec = policy["extraction"]
        answer = call(spec["prompt"], policy)
        try:
            doc = parse_candidates(answer["response"])
        except ValueError:
            quality = {"valid": False}
        else:
            lessons = doc.lessons
            quality = {
                "valid": True,
                "proposed": len(lessons),
                "supported_references": sum(
                    set(v.evidence_ids) == {spec["evidence_id"]} for v in lessons
                ),
                "applicable": sum(
                    all(
                        term in v.model_dump_json().lower() for term in spec["required"]
                    )
                    for v in lessons
                ),
                "flagged_conflicts": sum(
                    v.comparison.decision == "conflict" for v in lessons
                ),
                "repeated_titles": len(lessons) - len({v.title for v in lessons}),
            }
        records.append(
            dict(repetition=repetition, task="extraction", **answer, **quality)
        )
        output.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    run(
        json.loads((HERE / "markdown-trials.json").read_text()),
        json.loads((HERE / "markdown-results.json").read_text()),
        args.output,
    )
