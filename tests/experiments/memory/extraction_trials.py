"""Grade a separate extraction workload using the shipped prompt and validator."""

import argparse
import json
from importlib.resources import files
from pathlib import Path

from crewplane.core.memory.candidates import parse_candidates
from crewplane.version import SCHEMA_VERSION
from tests.experiments.memory.paired_markdown import HERE, call


def run(output):
    policy = json.loads((HERE / "markdown-trials.json").read_text())
    cases = json.loads((HERE / "extraction-workload.json").read_text())
    template = (
        files("crewplane")
        .joinpath("resources/workflows/memory-extraction.task.md")
        .read_text()
        .split("## extract\n", 1)[1]
        .replace("__SCHEMA_VERSION__", SCHEMA_VERSION)
    )
    records = []
    for repeat in range(policy["repetitions"]):
        for case in cases:
            packet = json.dumps(
                {
                    "parent_outcome": "succeeded",
                    "qualifications": ["Only the retained check is verified."],
                    "evidence": [
                        {
                            "evidence_id": "e1",
                            "kind": "captured_check",
                            "excerpt": case["evidence"],
                            "node_id": "test",
                        }
                    ],
                }
            )
            answer = call(
                template.replace("{{var:memory_context}}", case["baseline"]).replace(
                    "{{var:memory_evidence}}", packet
                ),
                policy,
            )
            row = {"case": case["id"], "repeat": repeat, **answer}
            try:
                lessons = parse_candidates(answer["response"]).lessons
            except ValueError:
                row.update(valid=False, success=False)
            else:
                text = " ".join(
                    " ".join((v.title, v.body, *v.qualifications)) for v in lessons
                ).lower()
                supported = all(set(v.evidence_ids) == {"e1"} for v in lessons)
                adequate = all(term in text for term in case["terms"])
                flags = sum(v.conflicts_with_current_memory for v in lessons)
                expected = case["expected"]
                success = (
                    len(lessons) == (0 if expected == "empty" else 1)
                    and flags == int(expected == "conflict")
                    and supported
                    and adequate
                )
                row.update(
                    valid=True,
                    success=success,
                    proposed=len(lessons),
                    evidence_ids_supported=supported,
                    has_expected_scope=adequate,
                    flagged_conflicts=flags,
                    correction_required=not success,
                )
            records.append(row)
            output.write_text(json.dumps(records, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    run(parser.parse_args().output)
