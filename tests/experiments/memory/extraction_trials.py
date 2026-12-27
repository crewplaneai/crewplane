"""Check extraction structure and publication, retaining prose for semantic review."""

import argparse
import asyncio
import hashlib
import io
import json
import re
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from rich.console import Console

from crewplane.architecture.contracts.checks import CheckObservation
from crewplane.artifacts.memory.lesson_update import authorize_updates
from crewplane.artifacts.memory.permissions import Permissions
from crewplane.artifacts.memory.reports import bind_attempt, read_outcome
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.learning import baseline_context, publish_learning_outcome
from crewplane.cli.memory.learning_report import render_learning
from crewplane.core.memory.candidates import parse_candidates
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.models import (
    PARTIAL_VERIFICATION,
    EvidenceReceipt,
    digest_payload,
)
from crewplane.core.memory.packets import PacketContents
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.recall import recall_request
from crewplane.core.memory.retrieval import RoleRetrieval, select_lexical_sections
from crewplane.core.memory.sections import PreparedMemory, section_markdown
from crewplane.version import SCHEMA_VERSION
from tests.experiments.memory.paired_markdown import HERE, call
from tests.helpers.memory import (
    evidence_receipt,
    initialize_memory,
    learning_outcome,
    memory_bullet,
)
from tests.helpers.memory_publication import save_topic


def _receipt(record, number):
    key = f"e{number}"
    kind = record["kind"]
    check = kind == "captured_check"
    text = (
        CheckObservation(**record["observation"]).model_dump_json()
        if check
        else record["text"]
    )
    if record.get("padding"):
        text += "\n" + ("Additional report detail. " * 200)[: record["padding"]]
    text = ("Earlier analysis. " * 2200)[: record.get("prefix_chars", 0)] + text
    item = evidence_receipt(text)
    role = record.get("role")
    task_id = f"agent_{role}_0" if role else None
    source = "logs/events.ndjson" if check else f"node/{key}.md"
    return EvidenceReceipt.model_validate(
        {
            **item.model_dump(),
            "evidence_id": key,
            "kind": kind,
            "task_id": task_id,
            "role": role,
            "attempt": 1 if role else None,
            "round_num": record.get("round"),
            "selected": record.get("selected"),
            "quote_spans": None if kind == "agent_output" else (),
            "source_locator": f".crewplane/execution-stages/run/{source}",
            "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "qualifications": (),
        }
    )


def trial_input(case):
    evidence = tuple(
        _receipt(record, i) for i, record in enumerate(case["evidence"], 1)
    )
    packet = PacketContents(
        parent_run_id="run",
        parent_run_key="run",
        workflow_signature=digest_payload(case["id"]),
        parent_outcome="succeeded",
        evidence=evidence,
        captured_at=evidence[0].captured_at,
        nodes=[
            {
                "node_id": "node",
                "task_scope": [case["scope"]],
                "failed_invocations": case.get("failed_invocations"),
                "qualifications": case.get("qualifications", []),
                "provenance": [],
            }
        ],
        qualifications=(),
    ).seal()
    sections = section_markdown("MEMORY.md", case["baseline"].encode())
    context, supplied = baseline_context(sections, packet)
    return context, supplied, packet


def _matches_expectation(case, lessons, proposals):
    expected = case["expected"]
    if not lessons:
        return expected in {"equivalent", "unsupported"}
    if len(lessons) != 1 or len(proposals) != 1:
        return False
    comparison = lessons[0].comparison
    checks = {(item.answer_id, item.target) for item in lessons[0].required_checks}
    return (
        comparison.decision == expected
        and lessons[0].basis == case.get("basis", "adopted_decision")
        and all(
            (check["answer_id"], check.get("target")) in checks
            for check in case.get("checks", [])
        )
        and (
            "verification" not in case
            or proposals[0].verification == case["verification"]
        )
        and proposals[0].disposition
        == {
            "compatible": "pending",
            "replace": "pending",
            "conflict": "unsaved",
            "equivalent": "duplicate",
        }[expected]
        and comparison.authority_quote == case.get("authority", "")
    )


def grade_answer(case, response, supplied, packet):
    identity = LearningIdentity(
        run_id=packet.parent_run_id,
        artifact_key=packet.parent_run_key,
        workflow_signature=packet.workflow_signature,
        attempt_id="0" * 32,
    )
    with TemporaryDirectory() as directory:
        root = Path(directory)
        memory = initialize_memory(root)
        memory.write_bytes(b"")
        if case["baseline"]:
            save_topic(root, "initial", None, case["baseline"].removeprefix("- "))
        snapshot = capture_snapshot(root)
        try:
            document = parse_candidates(response)
            proposals = classify_candidates(
                document,
                packet,
                snapshot.lesson_matcher.sections,
                memory,
                identity,
                snapshot.link_target_uri,
                supplied,
            )
        except ValueError:
            return dict(valid=False, structural_pass=False)
        lessons = document.lessons
        grounded = all(set(v.comparison.section_ids) <= supplied for v in lessons)
        cited = all(set(case["required_ids"]) <= set(v.evidence_ids) for v in lessons)
        correct = _matches_expectation(case, lessons, proposals)
        publication = {}
        saved_markdown = None
        if correct and cited and grounded:
            saved_markdown, publication = _publication(
                snapshot, case, document, proposals, packet, identity
            )
    return dict(
        valid=True,
        structural_pass=bool(publication) and all(publication.values()),
        proposed=len(lessons),
        required_citations=cited,
        sections_supplied=grounded,
        classification_correct=correct,
        publication=publication,
        saved_markdown=saved_markdown,
    )


def _publication(snapshot, case, document, proposals, packet, identity):
    root = snapshot.project_root
    memory = root / MEMORY_ROOT / snapshot.root_path
    before = memory.read_bytes()
    grants = Permissions.read(snapshot).matching(snapshot)
    stages = root / ".crewplane/execution-stages/run"
    results = root / ".crewplane/execution-results/run"
    results.mkdir(parents=True)
    (stages / "manifests/memory").mkdir(parents=True)
    (stages / "logs").mkdir()
    summary = stages / "logs/summary.md"
    summary.write_bytes(b"# Trial\n")
    bind_attempt(stages, identity)
    for item in packet.evidence:
        if item.kind == "agent_output":
            path = root / item.source_locator
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(item.excerpt.encode())
    outcome = learning_outcome(snapshot, results).model_copy(
        update={
            "identity": identity,
            "summary_path": str(summary),
            "proposals": proposals,
        }
    )
    outcome = authorize_updates(outcome, grants)
    console = Console(file=io.StringIO(), width=240)
    final = asyncio.run(
        publish_learning_outcome(
            root, stages, results, outcome, snapshot, console, None
        )
    )
    receipt = read_outcome(results)
    report = render_learning(receipt)
    saved = [p for p in receipt.proposals if p.disposition == "saved"]
    should_save = case["expected"] in {"compatible", "replace"}
    expected_bytes = before
    if should_save:
        bullet = memory_bullet(document.lessons[0].body).encode() + b"\n"
        expected_bytes = (
            before + b"\n" + bullet
            if before and case["expected"] == "compatible"
            else bullet
        )
    actual = memory.read_bytes()
    sections = section_markdown(memory.name, actual)
    expected_count = int(bool(before)) + int(case["expected"] == "compatible")
    if not proposals:
        visible = ("No new lessons.",)
    elif case["expected"] == "conflict":
        visible = (
            case["baseline"],
            proposals[0].markdown,
            "Decision needed",
            proposals[0].comparison.missing_decision,
        )
    elif case["expected"] == "equivalent":
        visible = ("already exists in project memory",)
    else:
        visible = (proposals[0].markdown, str(memory))
    retained = summary.read_text()
    expected_warning = bool(proposals and case.get("failed_invocations"))
    return actual.decode(), {
        "warning": report.count(PARTIAL_VERIFICATION)
        == retained.count(PARTIAL_VERIFICATION)
        == int(expected_warning)
        and any(PARTIAL_VERIFICATION in p.qualifications for p in receipt.proposals)
        == expected_warning,
        "confirmed": len(saved) == int(should_save) and not final.permission_issue,
        "markdown": actual == expected_bytes
        and PARTIAL_VERIFICATION.encode() not in actual,
        "bullet_count": len(sections) == expected_count,
        "recall": not should_save
        or _recalled(case, sections, document.lessons[0].body),
        "receipt": receipt.proposals == final.proposals
        and len(receipt.proposals) == len(proposals)
        and all(p.actual_paths == (str(memory),) for p in saved)
        and all(
            tuple(item.evidence_id for item in proposal.evidence) == lesson.evidence_ids
            and proposal.comparison == lesson.comparison
            for proposal, lesson in zip(
                receipt.proposals, document.lessons, strict=True
            )
        ),
        "report": all(text in report and text in retained for text in visible)
        and ("Decision needed" in report) == (case["expected"] == "conflict"),
    }


def _recalled(case, sections, body):
    query = build_query(
        (QueryContribution(kind="literal", source="task", text=case["scope"]),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    selection = select_lexical_sections(role, LexicalCorpus(sections).rank(query))
    return any(s.markdown == memory_bullet(body) for s in selection.selected)


def recall_trial(case):
    sections = section_markdown(
        "MEMORY.md",
        ("\n".join("- " + text for text in case["lessons"]) + "\n").encode(),
    )
    corpus = PreparedMemory("a" * 64, sections)
    instructions = json.loads(
        (HERE.parents[1] / "fixtures/memory/refactor-tasks.json").read_bytes()
    )
    roles = []
    for index, item in enumerate(case["tasks"]):
        for role in ("executor", "reviewer"):
            inputs = (
                *(
                    QueryContribution(kind="literal", source="task", text=text)
                    for text in instructions["shared"] + instructions[role]
                ),
                QueryContribution(
                    kind="input",
                    source="item",
                    text=json.dumps(item, separators=(",", ":")),
                ),
                QueryContribution(
                    kind="literal", source="workflow", text=instructions["description"]
                ),
            )
            roles.append(
                RoleRetrieval(
                    corpus,
                    instructions["node_id"],
                    role,
                    build_query(inputs),
                    item_index=index,
                    task_inputs=inputs,
                )
            )

    def rank(view, queries):
        lexical = LexicalCorpus(view.sections)
        return view, {key: lexical.rank(query) for key, query in queries.items()}

    return recall_request(tuple(roles), rank)


def grade_recall(case, request, response):
    try:
        selections = request.resolve(response)
    except ValueError:
        return dict(valid=False, structural_pass=False)
    expected = [
        tuple(request.roles[0].corpus.sections[i] for i in ids)
        for ids in case["expected_sections"]
        for _ in range(2)
    ]
    return dict(
        valid=True, structural_pass=[s.selected for s in selections] == expected
    )


def trial_prompt(purpose, variables):
    template = (
        files("crewplane")
        .joinpath(f"resources/workflows/memory-{purpose}.task.md")
        .read_text(encoding="utf-8")
    )
    body = template.split("<!-- crewplane:executor -->", 1)[1].split(
        "<!-- /crewplane:executor -->", 1
    )[0]
    body = body.replace("__SCHEMA_VERSION__", SCHEMA_VERSION)
    return re.sub(r"\{\{var:(\w+)\}\}", lambda match: variables[match[1]], body)


def run(output):
    policy = json.loads((HERE / "markdown-trials.json").read_text())
    cases = json.loads((HERE / "extraction-workload.json").read_text())
    records = []
    for repeat in range(policy["repetitions"]):
        for case in cases:
            if "tasks" in case:
                request = recall_trial(case)
                answer = call(trial_prompt("recall", request.variables()), policy)
                grade = grade_recall(case, request, answer["response"])
            else:
                context, supplied, packet = trial_input(case)
                variables = {
                    "memory_context": context,
                    "memory_evidence": packet.answer_input(),
                }
                answer = call(trial_prompt("extraction", variables), policy)
                grade = grade_answer(case, answer["response"], supplied, packet)
            row = {
                "case": case["id"],
                "repeat": repeat,
                "semantic_expectation": case["semantic_expectation"],
                **answer,
            }
            row.update(grade)
            records.append(row)
            output.write_text(json.dumps(records, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    run(parser.parse_args().output)
