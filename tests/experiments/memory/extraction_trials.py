"""Grade a separate extraction workload using the shipped prompt and validator."""

import argparse
import json
import re
from importlib.resources import files
from pathlib import Path

from crewplane.cli.memory.learning import baseline_context
from crewplane.core.memory.candidates import parse_candidates
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.sections import section_markdown
from crewplane.version import SCHEMA_VERSION
from tests.experiments.memory.paired_markdown import HERE, call
from tests.helpers.memory import evidence_receipt


def trial_input(case):
    item = evidence_receipt(case["evidence"]).model_copy(
        update={
            "evidence_id": "e1",
            "kind": "provider_process"
            if case["id"] == "unsupported"
            else "captured_check",
            "qualifications": (),
        }
    )
    identity = dict(
        parent_run_id=item.run_id,
        parent_run_key=item.run_id,
        workflow_signature=digest_payload(case["id"]),
        parent_outcome="succeeded",
        evidence=[item.semantic_payload()],
        qualifications=(),
        omissions=(),
    )
    packet = EvidencePacket.model_validate(
        {
            **identity,
            "captured_at": item.captured_at,
            "evidence": (item,),
            "packet_digest": digest_payload(identity),
        }
    )
    sections = section_markdown("MEMORY.md", case["baseline"].encode())
    context, supplied = baseline_context(sections, packet)
    return context, supplied, packet


def grade_answer(case, response, supplied, packet):
    try:
        document = parse_candidates(response)
    except ValueError:
        return {"valid": False, "success": False}
    expected = case["expected"]
    lessons = document.lessons
    known = {item.evidence_id for item in packet.evidence}
    supported = all(v.evidence_ids and set(v.evidence_ids) <= known for v in lessons)
    grounded = all(set(v.comparison.section_ids) <= supplied for v in lessons)
    advice = " ".join(v.body for v in lessons).lower()
    adequate = all(term in advice for term in case["terms"]) and not any(
        term in advice for term in case.get("excluded_terms", ())
    )
    if change := case.get("limit_change"):
        previous, approved = change
        # Allow the old limit only as the starting point of the approved change.
        limits = re.findall(rf"\b(?:from {previous}(?: items)? to )?(\d+)\b", advice)
        adequate = adequate and set(limits) == {str(approved)}
    try:
        proposals = classify_candidates(
            document,
            packet,
            section_markdown("MEMORY.md", case["baseline"].encode()),
            Path(".crewplane/memory/MEMORY.md"),
            LearningIdentity(
                run_id=packet.parent_run_id,
                artifact_key=packet.parent_run_key,
                workflow_signature=packet.workflow_signature,
                attempt_id="0" * 32,
            ),
            supplied_section_ids=supplied,
        )
    except ValueError:
        return {"valid": False, "success": False}
    expected_dispositions = {
        "compatible": ["pending"],
        "replace": ["pending"],
        "conflict": ["unsaved"],
        "equivalent": ["duplicate"],
        "unsupported": [],
    }
    if not lessons:
        correct = expected in {"equivalent", "unsupported"}
    else:
        correct = (
            len(lessons) == 1
            and lessons[0].comparison.decision == expected
            and [p.disposition for p in proposals] == expected_dispositions[expected]
        )
    success = correct and supported and grounded and adequate
    return dict(
        valid=True,
        success=success,
        proposed=len(lessons),
        evidence_ids_supported=supported,
        sections_supplied=grounded,
        has_expected_scope=adequate,
        correction_required=not success,
    )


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
            context, supplied, packet = trial_input(case)
            answer = call(
                template.replace("{{var:memory_context}}", context).replace(
                    "{{var:memory_evidence}}", packet.model_dump_json(indent=2)
                ),
                policy,
            )
            row = {"case": case["id"], "repeat": repeat, **answer}
            row.update(grade_answer(case, answer["response"], supplied, packet))
            records.append(row)
            output.write_text(json.dumps(records, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    run(parser.parse_args().output)
