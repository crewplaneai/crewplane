from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from crewplane.artifacts.atomic import atomic_write_json, json_bytes
from crewplane.artifacts.expansions import reconstruct_expansions
from crewplane.artifacts.memory.evidence import (
    NoEligibleEvidence,
    capture_evidence,
    pack_evidence,
)
from crewplane.artifacts.memory.outcomes import (
    node_invocation_outcome,
    read_invocations,
    read_process_evidence,
    read_review,
)
from crewplane.artifacts.memory.receipts import PACKET_LIMIT_BYTES, read_packet
from crewplane.artifacts.naming import node_state_relative_path
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.core.config import MemorySettings
from crewplane.core.execution_state import ResumeOrigin, ReviewCheckpointResumeSummary
from crewplane.core.memory.lesson_rendering import render_candidate
from crewplane.core.memory.markdown import MAX_MARKDOWN_LINES
from crewplane.core.memory.models import (
    PARTIAL_VERIFICATION,
    EvidenceReceipt,
    digest_payload,
)
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.preflight import PreflightWorkflowSource
from crewplane.core.preflight.source import load_workflow_source_for_preflight
from crewplane.core.review_contract import render_no_findings_review_contract
from crewplane.core.workflow.keywords import ProviderRole, ReviewStartsWith
from crewplane.core.workflow.models import ProviderSpec
from tests.helpers.foreach import (
    copy_foreach_fixture,
    workflow_document,
    write_workflow_document,
)
from tests.helpers.memory import compatible_lesson, evidence_receipt, initialize_memory
from tests.helpers.memory_runtime import setup_parent
from tests.helpers.mock_resume import write_executor_fixture
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.workflow_runner_support import (
    mock_runner_config,
    runner_workflow,
)
from tests.unit.artifacts.review_loop_status_support import (
    create_referenced_outputs,
    valid_status_payload,
    write_status,
)


def review_history(
    tmp_path: Path,
    rounds: int = 2,
    audits: int = 1,
    approve_seed: bool = False,
    review_text: str | None = None,
    review_starts_with: ReviewStartsWith = "reviewer",
):
    initialize_memory(tmp_path)
    fixtures = tmp_path / "fixtures"
    root = fixtures / "build.node"
    root.mkdir(parents=True)
    for number in range(rounds + 1):
        issue = (
            "Emphasis bypasses prerequisite validation."
            if number == 0
            else f"Unresolved finding {number}."
        )
        review = review_text or (
            f"## Major Issues\n1. {issue}\n\n## Minor Issues\nNone\n\n"
            "## Nitpicks\nNone\n\n---\nVERDICT: CHANGES_REQUESTED\n"
        )
        (root / f"reviewer-round-{number}.md").write_bytes(review.encode())
        if number:
            (root / f"executor-round-{number}.md").write_bytes(
                (
                    "Corrected emphasized prerequisites."
                    if number == 1
                    else f"Further corrections. Change {number}. " + "文" * 5000
                ).encode()
            )
    if approve_seed:
        audit = root / "review-audit-round-2"
        audit.mkdir()
        (audit / "reviewer.md").write_bytes(
            render_no_findings_review_contract().encode()
        )
        if rounds == 2:
            # No progress selects the first of two identical outputs.
            (root / "executor-round-1.md").write_bytes(
                (root / "executor-round-2.md").read_bytes()
            )
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True}
    )
    config.settings.memory = MemorySettings(extractor="alpha")
    config.settings.sequential_consensus_on_exhaustion = "continue"
    workflow = runner_workflow("Fix prerequisite validation.")
    node = workflow.nodes[0]
    node.memory = True
    node.depth = rounds - 1
    node.audit_rounds = audits
    node.review_starts_with = review_starts_with
    node.providers.append(ProviderSpec(provider="alpha", role=ProviderRole.REVIEWER))
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    parent = asyncio.run(
        execute_workflow_run(
            config, source, False, True, Console(), project_root=tmp_path
        )
    )
    assert parent.can_learn
    return parent


@requires_project_memory
def test_empty_peer_review_is_reported_alongside_verified_approval(tmp_path):
    initialize_memory(tmp_path)
    fixtures = tmp_path / "fixtures"
    root = fixtures / "build.node"
    root.mkdir(parents=True)
    approval = render_no_findings_review_contract()
    (root / "executor.md").write_bytes(b"Corrected prerequisite validation.")
    (root / "alpha_reviewer_0.md").write_bytes(approval.encode())
    (root / "alpha_reviewer_1.md").write_bytes(b"  ")
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True}
    )
    config.settings.memory = MemorySettings(extractor="alpha")
    workflow = runner_workflow("Fix prerequisite validation.")
    node = workflow.nodes[0]
    node.memory = True
    node.depth = 1
    node.continue_on_failure = True
    node.providers.extend(
        ProviderSpec(provider="alpha", role=ProviderRole.REVIEWER) for _ in range(2)
    )
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    parent = asyncio.run(
        execute_workflow_run(
            config, source, False, True, Console(), project_root=tmp_path
        )
    )
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert "Review consensus reached: False" in " ".join(packet.nodes[0].qualifications)
    assert [
        (e.task_id, e.excerpt)
        for e in packet.evidence
        if e.selected and e.role == "reviewer"
    ] == [("alpha_reviewer_0", approval)]
    assert any(
        "verified final review unavailable" in omission
        and "alpha_reviewer_1" in omission
        for omission in packet.omissions
    )


@requires_project_memory
def test_review_history_keeps_initial_finding_correction_and_rebuttal(tmp_path: Path):
    parent = review_history(tmp_path)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert len({item.evidence_id for item in packet.evidence}) == 5
    assert [(item.role, item.round_num, item.selected) for item in packet.evidence] == [
        ("reviewer", 0, False),
        ("executor", 1, False),
        ("reviewer", 1, False),
        ("executor", 2, True),
        ("reviewer", 2, True),
    ]
    assert "Emphasis bypasses" in packet.evidence[0].excerpt
    assert "Corrected emphasized" in packet.evidence[1].excerpt
    assert len(packet.evidence[3].excerpt) == 4096
    assert "Unresolved finding 2" in packet.evidence[4].excerpt


@requires_project_memory
@pytest.mark.parametrize("padding", [0, 4300])
def test_unstructured_review_preserves_references_without_authorizing_edits(
    tmp_path, padding
):
    decision = "The release board adopted the [billing guide][guide] for invoices."
    review = f"{decision}\n\n{'x' * padding}\n\n[guide]: https://example.com/billing\n"
    parent = review_history(tmp_path, review_text=review)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    receipt = next(item for item in packet.evidence if item.role == "reviewer")
    assert decision in receipt.excerpt
    assert receipt.quote_spans == ()
    assert not receipt.contains_quote(decision)

    lesson = compatible_lesson(
        title="Billing",
        body="Follow the [billing guide][guide] before publishing invoices.",
        evidence_ids=(receipt.evidence_id,),
    )
    rendered = render_candidate(
        lesson, {receipt.evidence_id: receipt}, tmp_path / ".crewplane/memory/MEMORY.md"
    )
    assert "[GUIDE]: <https://example.com/billing>" in rendered.markdown


@requires_project_memory
def test_five_outputs_retain_failed_check_and_recheck_in_order(tmp_path):
    parent = review_history(tmp_path)
    path = parent.stages_dir / "logs/events.ndjson"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    event = next(
        row
        for row in events
        if row["event_type"] == "invocation_finished"
        and row["role"] == "executor"
        and row["round_num"] == 1
    )
    event["checks"] = {
        "observations": [
            dict(
                ordinal=1,
                result="failed",
                targets=["test_title"],
                passed=40,
                failed=16,
                skipped=0,
            ),
            dict(
                ordinal=2,
                result="passed",
                targets=["test_title", "test_body"],
                passed=48,
                failed=0,
                skipped=0,
            ),
        ]
    }
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in events))
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert [e.kind for e in packet.evidence] == ["agent_output"] * 2 + [
        "captured_check"
    ] * 2 + ["agent_output"] * 3
    assert len({e.evidence_id for e in packet.evidence}) == 7
    first, last = packet.evidence[2:4]
    state = json.loads(
        (parent.stages_dir / node_state_relative_path("build.node")).read_bytes()
    )
    identity = (
        state["run_id"],
        state["run_key_name"],
        "build.node",
        "alpha_executor_0",
    )
    check_key = (*identity, "executor", None, 1, "captured_check", first.source_sha256)
    assert (
        first.evidence_id == "e-" + digest_payload((*check_key, 1, first.excerpt))[:24]
    )
    assert (
        first.source_sha256
        == last.source_sha256
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert not first.quote and not last.contains_quote("passed")
    assert [json.loads(item.excerpt)["passed"] for item in (first, last)] == [40, 48]
    assert all(
        e.attempt == 1 and e.round_num == 1 and not e.selected for e in (first, last)
    )
    (scope,) = packet.nodes[0].task_scope
    assert "executor" in scope and "reviewer" in scope
    assert scope.count("Fix prerequisite validation.") == 1
    assert "VERDICT:" not in packet.evidence[-1].quote
    assert "Major Issues" not in packet.evidence[0].quote
    assert "Emphasis bypasses" in packet.evidence[0].quote
    assert read_packet(parent.stages_dir) == packet
    clear_packet(parent)
    report = Path(packet.evidence[1].source_locator)
    original = report.read_bytes()
    for content in (b"altered", None):
        if content is None:
            report.unlink()
        else:
            report.write_bytes(content)
        damaged = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        assert "executor output unavailable" in " ".join(damaged.omissions)
        assert all(e.source_locator != str(report) for e in damaged.evidence)
        assert [
            e.evidence_id for e in damaged.evidence if e.kind == "captured_check"
        ] == [first.evidence_id, last.evidence_id]
        clear_packet(parent)
    report.write_bytes(original)

    state_path = parent.stages_dir / node_state_relative_path("build.node")
    state = json.loads(state_path.read_bytes())
    descriptor = next(
        item
        for item in state["memory_outputs"]
        if parent.stages_dir / item["relative_path"] == report
    )
    descriptor["selected"] = True
    atomic_write_json(state_path, state)
    disputed = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert "selection" in " ".join(disputed.omissions)
    assert all(e.source_locator != str(report) for e in disputed.evidence)
    checks = [e for e in disputed.evidence if e.kind == "captured_check"]
    assert [e.evidence_id for e in checks] == [first.evidence_id, last.evidence_id]
    assert all(e.selected is None for e in checks)
    assert read_packet(parent.stages_dir) == disputed
    clear_packet(parent)
    descriptor["selected"] = False
    atomic_write_json(state_path, state)

    event["checks"]["observations"][1]["raw"] = "private-diagnostic"
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in events))
    limited = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert len(limited.evidence) == 5
    assert "check capture incomplete" in " ".join(limited.omissions)
    assert "private-diagnostic" not in limited.model_dump_json()


@requires_project_memory
def test_empty_review_selection_rejects_stale_flags_but_keeps_checks(tmp_path):
    parent = review_history(tmp_path)
    path = parent.stages_dir / "logs/events.ndjson"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    event = next(
        row
        for row in events
        if row["event_type"] == "invocation_finished"
        and row["role"] == "executor"
        and row["round_num"] == 2
    )
    event["checks"] = {
        "observations": [
            dict(
                ordinal=1,
                result="passed",
                targets=["test_title"],
                passed=1,
                failed=0,
                skipped=0,
            )
        ]
    }
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in events))
    original = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    (check,) = (e for e in original.evidence if e.kind == "captured_check")
    assert check.selected
    clear_packet(parent)
    status = (
        Path(original.evidence[0].source_locator).parent
        / "review-state/review-loop-status.json"
    )
    payload = json.loads(status.read_bytes())
    payload.update(canonical_executor_outputs=[], reviewer_outputs=[])
    atomic_write_json(status, payload)

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert [e.evidence_id for e in packet.evidence if e.kind == "agent_output"] == [
        e.evidence_id
        for e in original.evidence
        if e.kind == "agent_output" and not e.selected
    ]
    (retained,) = (e for e in packet.evidence if e.kind == "captured_check")
    assert retained.evidence_id == check.evidence_id
    assert retained.selected is None
    assert "selection mismatch" in " ".join(packet.omissions)
    assert "verified final review unavailable" in " ".join(packet.omissions)
    assert read_packet(parent.stages_dir) == packet


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "changed",
        "wrong-role",
        "selected",
        "status",
        "final",
        "invalid-utf8",
        "escape",
        "wrong-digest",
        "oversized",
    ],
)
@requires_project_memory
def test_invalid_review_sources_keep_independent_work_and_uncertainty(tmp_path, damage):
    parent = review_history(tmp_path)
    state_path = parent.stages_dir / node_state_relative_path("build.node")
    state = json.loads(state_path.read_bytes())
    item = next(
        d
        for d in state["memory_outputs"]
        if d["task_id"] == "alpha_executor_0" and d["round_num"] == 1
    )
    source = parent.stages_dir / item["relative_path"]
    if damage == "status":
        (source.parent / "review-state/review-loop-status.json").write_bytes(b"bad")
    elif damage == "final":
        (source.parent / "alpha_reviewer_0_round2.md").unlink()
    elif damage == "missing":
        source.unlink()
    elif damage == "changed":
        source.write_bytes(b"X" * item["size_bytes"])
    elif damage == "invalid-utf8":
        source.write_bytes(b"\xff")
        item.update(
            size_bytes=1, sha256=hashlib.sha256(source.read_bytes()).hexdigest()
        )
    elif damage == "escape":
        item["relative_path"] = "../outside.md"
    elif damage == "wrong-digest":
        item["sha256"] = "malformed"
    elif damage == "oversized":
        item["size_bytes"] = 16 * 1024 * 1024 + 1
    elif damage == "wrong-role":
        item["role"] = "reviewer"
    else:
        item["selected"] = True
    atomic_write_json(state_path, state)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert "Emphasis bypasses" in packet.evidence[0].quote
    assert packet.omissions
    if damage in {"status", "final"}:
        assert "verified final review unavailable" in " ".join(packet.omissions)
        assert all(e.selected is None for e in packet.evidence)
        assert "unknown" in " ".join(packet.nodes[0].qualifications)
    else:
        assert len(packet.evidence) == 4
        assert packet.evidence[-1].selected
        assert all(e.source_locator != str(source) for e in packet.evidence)


@requires_project_memory
def test_oversubscribed_history_prioritizes_final_review(tmp_path):
    parent = review_history(tmp_path, rounds=5)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert packet.omissions
    assert any(e.role == "reviewer" and e.selected for e in packet.evidence)
    assert [e.round_num for e in packet.evidence] == sorted(
        e.round_num for e in packet.evidence
    )
    assert len(json_bytes(packet.model_dump(mode="json"))) <= 65536


@requires_project_memory
def test_latest_review_with_unknown_selection_precedes_correction(tmp_path):
    parent = review_history(tmp_path)
    captured = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    correction, review = captured.evidence[-2:]
    review = review.model_copy(update={"selected": None})
    args = (parent.plan, "succeeded", captured.captured_at)
    # Leave room for either receipt alone, including the larger correction.
    required = pack_evidence(*args, (), (correction,), ())
    free = PACKET_LIMIT_BYTES - len(json_bytes(required.model_dump(mode="json")))

    packet = pack_evidence(
        *args, ("x" * (free - 256),), (correction, review), ("Earlier omission.",)
    )

    assert packet.evidence == (review,)
    assert packet.omissions == (
        "Earlier omission.",
        "build.node: selected executor agent_output: 1 omitted by packet byte bound.",
    )


@requires_project_memory
def test_audit_history_distinguishes_seeded_candidates(tmp_path):
    parent = review_history(tmp_path, audits=2)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    events = read_invocations(parent.stages_dir, parent.plan.run_id)
    invoked = {
        (e.get("audit_round_num"), e["round_num"], e["task_id"])
        for e in events.events
        if e["event_type"] == "invocation_finished"
    }
    coordinates = {(e.audit_round_num, e.round_num, e.task_id) for e in packet.evidence}
    assert {a for a, _, _ in coordinates} == {1, 2}
    assert coordinates <= invoked
    assert len(coordinates) == len(packet.evidence)
    assert any(e.selected and e.role == "reviewer" for e in packet.evidence)


@requires_project_memory
@pytest.mark.parametrize(("rounds", "producer"), [(2, 1), (5, 5)])
def test_selected_audit_seed_prioritizes_original_producer(tmp_path, rounds, producer):
    parent = review_history(tmp_path, rounds=rounds, audits=2, approve_seed=True)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    executors = [e for e in packet.evidence if e.role == "executor"]
    assert all(e.audit_round_num == 1 for e in executors)
    assert [e.round_num for e in executors if e.selected] == [producer]
    if rounds == 2:
        assert [e.round_num for e in executors] == [1, 2]
    else:
        assert packet.omissions
    assert any(
        e.role == "reviewer" and e.audit_round_num == 2 and e.selected
        for e in packet.evidence
    )
    status = parent.stages_dir / "build.node/review-state/review-loop-status.json"
    data = json.loads(status.read_bytes())
    (seed,) = data["canonical_executor_outputs"]
    assert (seed["producer_audit"], seed["producer_round"]) == (1, producer)
    seed["producer_audit"] = 2
    atomic_write_json(status, data)
    assert read_review(parent.stages_dir, parent.plan.nodes[0]).selected is None


def sequential_history(
    tmp_path, reports, findings=False, prompt="Fix prerequisite validation."
):
    initialize_memory(tmp_path)
    fixtures = tmp_path / "fixtures"
    root = fixtures / "build.node"
    root.mkdir(parents=True)
    for number, report in enumerate(reports, 1):
        (root / f"executor-round-{number}.md").write_bytes(report.encode())
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True}
    )
    config.settings.memory = MemorySettings(extractor="alpha")
    workflow = runner_workflow(prompt)
    node = workflow.nodes[0]
    node.memory = True
    node.depth = len(reports)
    node.findings = findings
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    return asyncio.run(
        execute_workflow_run(
            config, source, False, True, Console(), project_root=tmp_path
        )
    )


@requires_project_memory
def test_oversubscribed_sequential_history_keeps_final_correction(tmp_path):
    reports = [char * 4096 for char in "甲乙丙"]
    parent = sequential_history(tmp_path, reports)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert packet.omissions
    assert packet.evidence[-1].selected
    assert packet.evidence[-1].excerpt == reports[-1]
    assert len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES


@requires_project_memory
@pytest.mark.parametrize("history", ["review", "approved-seed", "sequential"])
def test_final_correction_precedes_unrelated_selected_outputs(tmp_path, history):
    if history == "sequential":
        parent = sequential_history(tmp_path, ["Initial attempt.", "文" * 4096])
    elif history == "approved-seed":
        parent = review_history(tmp_path, audits=2, approve_seed=True)
    else:
        parent = review_history(tmp_path)
    captured = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    research = evidence_receipt("甲" * 4096, parent.plan.run_id, "research")
    analysis = evidence_receipt("乙" * 4096, parent.plan.run_id, "analysis").model_copy(
        update={"evidence_id": "e-analysis"}
    )

    packet = pack_evidence(
        parent.plan,
        "succeeded",
        captured.captured_at,
        captured.qualifications,
        (research, analysis, *captured.evidence),
        (),
        captured.nodes,
    )

    selected = [item for item in captured.evidence if item.selected]
    assert [item for item in packet.evidence if item.selected] == [research, *selected]
    assert any("analysis" in omission for omission in packet.omissions)
    assert len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES


@requires_project_memory
def test_earlier_reviews_precede_unrelated_selected_output(tmp_path):
    parent = review_history(tmp_path)
    captured = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    related = tuple(
        item for item in captured.evidence if item.selected or item.role == "reviewer"
    )
    args = (parent.plan, "succeeded", captured.captured_at)
    required = pack_evidence(*args, (), related, ())
    free = PACKET_LIMIT_BYTES - len(json_bytes(required.model_dump(mode="json")))
    unrelated = evidence_receipt("Research notes.", parent.plan.run_id, "research")

    packet = pack_evidence(
        *args, ("x" * (free - 256),), (unrelated, *captured.evidence), ()
    )

    assert packet.evidence == related
    assert "Emphasis bypasses" in packet.evidence[0].excerpt
    assert any("research" in omission for omission in packet.omissions)


@requires_project_memory
@pytest.mark.parametrize(
    ("role", "round_num"), [("executor", 1), ("executor", 2), ("reviewer", 1)]
)
def test_review_checks_precede_unrelated_selected_output(tmp_path, role, round_num):
    if role == "reviewer":
        parent = review_history(
            tmp_path,
            review_starts_with="executor",
            review_text=render_no_findings_review_contract(),
        )
    else:
        parent = review_history(tmp_path)
    path = parent.stages_dir / "logs/events.ndjson"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    invocation = next(
        row
        for row in events
        if row["event_type"] == "invocation_finished"
        and row["role"] == role
        and row["round_num"] == round_num
    )
    invocation["checks"] = {
        "observations": [
            dict(ordinal=1, result="passed", passed=1, failed=0, skipped=0),
            dict(ordinal=2, result="failed", passed=0, failed=1, skipped=0),
        ]
    }
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in events))
    captured = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    related = captured.evidence
    checks = [json.loads(e.excerpt) for e in related if e.kind == "captured_check"]
    assert [check["result"] for check in checks] == ["passed", "failed"]

    # Leave space for the review history and an omission, but no extra report.
    args = (parent.plan, "succeeded", captured.captured_at)
    required = pack_evidence(*args, (), related, ())
    free = PACKET_LIMIT_BYTES - len(json_bytes(required.model_dump(mode="json")))
    unrelated = evidence_receipt("Research notes.", parent.plan.run_id, "research")
    packet = pack_evidence(*args, ("x" * (free - 256),), (unrelated, *related), ())

    assert packet.evidence == related
    assert any("research" in omission for omission in packet.omissions)


@requires_project_memory
@pytest.mark.parametrize("earlier_quote", [False, True])
def test_truncated_executor_keeps_verified_findings_with_origin(
    tmp_path, earlier_quote
):
    finding = "Reject missing prerequisites."
    prefix = f'Earlier proposal: "{finding}"\n' if earlier_quote else ""
    report = prefix + "x" * 4096 + f"\n<!-- findings -->{finding}<!-- /findings -->"
    parent = sequential_history(tmp_path, [report], findings=True)
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    original, supplement = packet.evidence
    assert original.excerpt == report[:4096]
    assert supplement.excerpt == finding
    assert supplement.task_id == original.task_id
    assert supplement.round_num == original.round_num
    assert supplement.attempt == original.attempt
    assert original.evidence_id in " ".join(supplement.qualifications)
    assert read_packet(parent.stages_dir) == packet
    clear_packet(parent)
    assert supplement.source_locator == original.source_locator
    assert supplement.source_sha256 == original.source_sha256
    findings = parent.results_dir / parent.plan.nodes[0].artifact_contract.findings_path
    assert str(findings) in " ".join(supplement.provenance)
    state = json.loads(
        (parent.stages_dir / node_state_relative_path("build.node")).read_bytes()
    )
    (item,) = state["memory_outputs"]
    report_key = (
        state["run_id"],
        state["run_key_name"],
        "build.node",
        item["task_id"],
        None,
        1,
        1,
        "agent_output",
        item["relative_path"],
        item["sha256"],
    )
    assert original.evidence_id == "e-" + digest_payload(report_key)[:24]
    findings_digest = hashlib.sha256(findings.read_bytes()).hexdigest()
    supplement_key = (original.evidence_id, "findings", findings_digest)
    assert supplement.evidence_id == "e-" + digest_payload(supplement_key)[:24]
    findings.write_bytes(b"altered")
    limited = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert [item.evidence_id for item in limited.evidence] == [original.evidence_id]
    assert limited.omissions


@requires_project_memory
def test_missing_findings_precede_history_omissions(tmp_path):
    report = "Checked.<!-- findings -->done<!-- /findings -->"
    parent = sequential_history(tmp_path, [report], findings=True)
    node = parent.plan.nodes[0]
    (parent.results_dir / node.artifact_contract.findings_path).unlink()
    path = parent.stages_dir / node_state_relative_path(node.id)
    state = json.loads(path.read_bytes())
    state["omitted_memory_outputs"] = 1
    atomic_write_json(path, state)

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert packet.evidence[0].excerpt == report
    findings, history = packet.omissions
    assert "findings unavailable" in findings
    assert "1 invocation descriptors omitted" in history


@requires_project_memory
@pytest.mark.parametrize("duplicate", [False, True])
def test_visible_findings_still_require_one_block_in_full_report(tmp_path, duplicate):
    block = "<!-- findings -->done<!-- /findings -->"
    report = block + "x" * 4096
    parent = sequential_history(tmp_path, [report], findings=True)
    if duplicate:
        path = parent.stages_dir / node_state_relative_path("build.node")
        state = json.loads(path.read_bytes())
        (item,) = state["memory_outputs"]
        changed = (report[: -len(block)] + block).encode()
        (parent.stages_dir / item["relative_path"]).write_bytes(changed)
        item["sha256"] = hashlib.sha256(changed).hexdigest()
        atomic_write_json(path, state)

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    (retained,) = packet.evidence
    assert retained.selected and retained.excerpt == report[:4096]
    unavailable = "findings attribution unavailable" in " ".join(packet.omissions)
    assert unavailable == duplicate


@requires_project_memory
def test_unmatched_findings_keep_report_after_grouped_history_omissions(tmp_path):
    report = "x" * 4096 + "<!-- findings -->done<!-- /findings -->"
    parent = sequential_history(tmp_path, [report] * 5, findings=True)
    path = parent.stages_dir / node_state_relative_path("build.node")
    state = json.loads(path.read_bytes())
    *earlier, final = sorted(
        state["memory_outputs"], key=lambda item: item["round_num"]
    )
    for item in earlier:
        item["sha256"] = "0" * 64
    changed = report.replace("done", "lost").encode()
    (parent.stages_dir / final["relative_path"]).write_bytes(changed)
    final["sha256"] = hashlib.sha256(changed).hexdigest()
    atomic_write_json(path, state)

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    (retained,) = packet.evidence
    assert retained.selected and retained.source_sha256 == final["sha256"]
    task = final["task_id"]
    assert packet.omissions == (
        f"build.node: {task} audit None round 1, {task} audit None round 2, "
        f"{task} audit None round 3 and 1 more: executor output unavailable or invalid (ValueError).",
        f"build.node: {task} audit None round 5: findings attribution unavailable.",
    )


@requires_project_memory
def test_primary_reports_precede_findings_supplements_across_nodes(tmp_path):
    report = "x" * 4096 + "<!-- findings -->" + "y" * 4096 + "<!-- /findings -->"
    parent = sequential_history(tmp_path, [report], findings=True)
    captured = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    first, supplement = captured.evidence
    second = first.model_copy(
        update={
            "node_id": "deploy",
            "task_id": "deploy.executor",
            "source_locator": "deploy.md",
            "evidence_id": "e-deploy",
        }
    )
    args = (parent.plan, "succeeded", captured.captured_at)
    primary = pack_evidence(*args, (), (first, second), ())
    free = PACKET_LIMIT_BYTES - len(json_bytes(primary.model_dump(mode="json")))
    packet = pack_evidence(
        *args, ("x" * (free - 1024),), (first, supplement, second), ()
    )
    assert packet.evidence == (first, second)
    assert len(packet.omissions) == 1
    assert len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES


@requires_project_memory
@pytest.mark.parametrize("prefix", ["", "{{file:empty.txt}}"])
def test_frozen_scope_marks_excluded_inline_substitutions(
    tmp_path, monkeypatch, prefix
):
    monkeypatch.setenv("NEGATION", "not")
    (tmp_path / "empty.txt").write_bytes(b"")
    prompt = prefix + "Do {{env:NEGATION}} enable deployment."
    parent = sequential_history(tmp_path, ["Checked staging."], prompt=prompt)
    (selection,) = parent.plan.memory_selections
    assert "not" not in selection.query.text
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    task, exclusions = packet.nodes[0].task_scope
    assert task == "executor: Do [source omitted] enable deployment."
    assert "environment values are excluded" in exclusions
    assert "NEGATION" not in packet.model_dump_json()


@requires_project_memory
def test_frozen_scope_preserves_joins_and_exclusions_without_recalled_text(tmp_path):
    from crewplane.core.memory.query import (
        QueryContribution,
        QueryExclusion,
        build_query,
    )

    _, parent, _, _, _ = setup_parent(tmp_path)
    (selection,) = parent.plan.memory_selections
    query = build_query(
        (
            QueryContribution(kind="literal", source="task", text="Enable "),
            QueryContribution(
                kind="variable", source="mode", text="strict", joins_previous=True
            ),
            QueryContribution(
                kind="literal", source="task", text=" mode.", joins_previous=True
            ),
            QueryContribution(
                kind="identifier", source="synthetic", text="private-identifier"
            ),
        ),
        exclusions=(
            QueryExclusion(
                source="private-variable", reason="sensitive variable is excluded"
            ),
            QueryExclusion(
                source="private-env", reason="environment values are excluded"
            ),
        ),
    )
    frozen = selection.model_copy(
        update={"query": query, "rendered": "private-recalled-text"}
    )
    plan = parent.plan.model_copy(update={"memory_selections": [frozen]})
    clear_packet(parent)
    packet = capture_evidence(plan, parent.stages_dir, parent.results_dir)
    task, exclusions = packet.nodes[0].task_scope
    assert task == "executor: Enable strict mode."
    assert "2 source exclusions" in exclusions
    assert "environment" in exclusions and "sensitive" in exclusions
    assert "private-" not in packet.model_dump_json()


@requires_project_memory
@pytest.mark.parametrize(
    ("kind", "inline_kind"),
    [
        ("input", "variable"),
        ("variable", "variable"),
        ("file", "variable"),
        ("input", "file"),
    ],
)
def test_frozen_scope_keeps_short_substitutions_inline_after_large_context(
    tmp_path, kind, inline_kind
):
    from crewplane.core.memory.query import QueryContribution, build_query

    _, parent, _, _, _ = setup_parent(tmp_path)
    (selection,) = parent.plan.memory_selections
    plan = parent.plan
    long_input = QueryContribution(kind=kind, source="data", text="x" * 3000)
    task = QueryContribution(
        kind="literal", source="instructions", text="Read the staging policy."
    )
    instruction = (
        QueryContribution(
            kind="literal", source="task", text="Do ", joins_previous=True
        ),
        QueryContribution(
            kind=inline_kind,
            source="negation",
            text="not",
            joins_previous=True,
        ),
        QueryContribution(
            kind="literal",
            source="task",
            text=" enable deployment.",
            joins_previous=True,
        ),
    )
    frozen = selection.model_copy(
        update={"query": build_query((long_input, *instruction, task))}
    )
    clear_packet(parent)
    packet = capture_evidence(
        plan.model_copy(update={"memory_selections": [frozen]}),
        parent.stages_dir,
        parent.results_dir,
    )
    scope = packet.nodes[0].task_scope[0]
    assert "Do not enable deployment." in scope
    assert "Read the staging policy." in scope
    assert f"[{kind} truncated]" in scope
    assert "[scope truncated]" in scope
    assert len(scope.removeprefix("executor: ")) <= 1536


def clear_packet(parent):
    (parent.stages_dir / "manifests/memory/evidence.json").unlink()


@pytest.mark.parametrize("spans", [[(-1, 1)], [(1, 20)], [(0, 3), (2, 4)]])
def test_receipt_rejects_quote_ranges_outside_or_overlapping_the_excerpt(spans):
    payload = evidence_receipt("report").model_dump()
    with pytest.raises(ValueError, match="within the verified excerpt"):
        EvidenceReceipt.model_validate({**payload, "quote_spans": spans})


@requires_project_memory
def test_verified_sources_tamper_rejection_and_saved_packet_reuse(tmp_path: Path):
    _config, parent, packet, _fixtures, _console = setup_parent(tmp_path)
    source = Path(packet.evidence[0].source_locator)
    source.write_bytes(b"tampered")
    assert (
        capture_evidence(parent.plan, parent.stages_dir, parent.results_dir) == packet
    )
    clear_packet(parent)
    with pytest.raises(NoEligibleEvidence, match="No new usable"):
        capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)


@pytest.mark.parametrize("corruption", ["expansion", "run-key", "findings"])
@requires_project_memory
def test_generated_evidence_isolates_invalid_retained_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
):
    root = tmp_path / "project"
    workflow = copy_foreach_fixture(root)
    parent, body = workflow_document(workflow)
    parent["memory"] = False
    write_workflow_document(workflow, parent, body)
    child = root / "analyze.md"
    payload, body = workflow_document(child)
    payload["memory"] = True
    write_workflow_document(child, payload, body)
    initialize_memory(root)
    monkeypatch.chdir(root)
    fixtures = tmp_path / "fixtures"
    write_executor_fixture(
        fixtures,
        "planner",
        '<!-- findings -->[{"chunk":"a"},{"chunk":"b"}]<!-- /findings -->',
    )
    write_executor_fixture(fixtures, "summarize", "Summary")
    node_ids = tuple(f"chunks.i{ordinal}.part.analyze" for ordinal in range(2))
    for node_id in node_ids:
        write_executor_fixture(
            fixtures, node_id, "Analysis\n<!-- findings -->done<!-- /findings -->"
        )
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True}
    )
    config.settings.memory = MemorySettings(learn=False)
    config.settings.max_concurrent_nodes = 1
    parent = asyncio.run(
        execute_workflow_run(
            config,
            load_workflow_source_for_preflight(workflow, root),
            False,
            True,
            Console(),
            project_root=root,
        )
    )
    assert parent.can_learn
    assert parent.plan is not None
    assert parent.stages_dir is not None and parent.results_dir is not None
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert [receipt.node_id for receipt in packet.evidence] == [
        node_ids[0],
        node_ids[1],
    ]
    clear_packet(parent)
    expanded = reconstruct_expansions(parent.plan, parent.stages_dir)
    node = next(node for node in expanded.plan.nodes if node.id == node_ids[0])
    assert node.expansion is not None
    state_path = parent.stages_dir / node_state_relative_path(node.id)
    state = json.loads(state_path.read_bytes())
    assert state["expansion"] == node.expansion.model_dump(mode="json")
    expected_qualifications = packet.qualifications
    if corruption in {"expansion", "run-key"}:
        if corruption == "expansion":
            state["expansion"]["digest"] = "0" * 64
        else:
            state["run_key_name"] = "other"
        atomic_write_json(state_path, state)
        expected_receipts = packet.evidence[1:]
        expected_qualifications = tuple(
            value
            for value in expected_qualifications
            if not value.startswith(f"{node.id}: ")
        )
        expected_error = "node state identity mismatch"
    else:
        (parent.results_dir / node.artifact_contract.findings_path).unlink()
        expected_receipts = packet.evidence
        expected_error = "findings artifact is unavailable"

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert [
        receipt.model_dump(exclude={"captured_at"}) for receipt in packet.evidence
    ] == [receipt.model_dump(exclude={"captured_at"}) for receipt in expected_receipts]
    assert packet.qualifications == expected_qualifications
    assert [node.node_id for node in packet.nodes] == [
        receipt.node_id for receipt in expected_receipts
    ]
    assert len(packet.omissions) == 1
    assert node_ids[0] in packet.omissions[0]
    assert expected_error in packet.omissions[0]
    assert read_packet(parent.stages_dir) == packet


@requires_project_memory
def test_unexpected_artifact_failure_propagates_without_saving(tmp_path: Path):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    clear_packet(parent)

    with (
        patch(
            "crewplane.artifacts.memory.evidence.read_verified_node_artifact",
            side_effect=RuntimeError("artifact verifier failed"),
        ),
        pytest.raises(RuntimeError, match="artifact verifier failed"),
    ):
        capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert not (parent.stages_dir / "manifests/memory/evidence.json").exists()


@pytest.mark.parametrize("field", ["run_id", "run_key_name", "workflow_signature"])
@requires_project_memory
def test_saved_packet_rejects_mismatched_plan_without_overwriting(
    tmp_path: Path, field: str
):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    packet_path = parent.stages_dir / "manifests/memory/evidence.json"
    saved = packet_path.read_bytes()
    plan = parent.plan.model_copy(update={field: "other"})

    with pytest.raises(ValueError, match="Saved memory packet does not belong"):
        capture_evidence(plan, parent.stages_dir, parent.results_dir)

    assert packet_path.read_bytes() == saved


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "other"),
        ("run_key_name", "other"),
        ("workflow_signature", "0" * 64),
        ("status", "cancelled"),
    ],
)
@requires_project_memory
def test_capture_rejects_ineligible_manifest_without_saving(
    tmp_path: Path, field: str, value: str
):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    clear_packet(parent)
    manifest_path = parent.stages_dir / "manifests/run.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest[field] = value
    if field == "status":
        manifest["cancel_reason"] = "cancelled before learning"
    atomic_write_json(manifest_path, manifest)

    with pytest.raises(NoEligibleEvidence, match="matching completed, non-cancelled"):
        capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert not (parent.stages_dir / "manifests/memory/evidence.json").exists()


@pytest.mark.parametrize("length", [4096, 4097])
@requires_project_memory
def test_receipt_preserves_unicode_excerpt_bounds_and_workspace_provenance(
    tmp_path: Path, length: int
):
    _config, parent, original, _fixtures, _console = setup_parent(tmp_path)
    clear_packet(parent)
    node = parent.plan.nodes[0]
    state_path = parent.stages_dir / node_state_relative_path(node.id)
    state = json.loads(state_path.read_bytes())
    payload = ("é" * length).encode("utf-8")
    source = Path(original.evidence[0].source_locator)
    source.write_bytes(payload)
    (descriptor,) = state["memory_outputs"]
    descriptor.update(
        size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest()
    )
    state["workspace"] = {"z": "last", "a": "first"}
    atomic_write_json(state_path, state)

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)

    assert len(packet.evidence) == 1
    receipt = packet.evidence[0]
    assert receipt.excerpt == "é" * 4096
    assert (
        receipt.excerpt_sha256 == hashlib.sha256(receipt.excerpt.encode()).hexdigest()
    )
    assert receipt.source_sha256 == descriptor["sha256"]
    assert receipt.source_locator == source.as_posix()
    assert receipt.evidence_id != original.evidence[0].evidence_id
    assert receipt.observed_at == original.evidence[0].observed_at
    assert receipt.captured_at == packet.captured_at
    expected_limits = original.evidence[0].qualifications
    if length > 4096:
        expected_limits += (
            "Excerpt includes only the first 4096 characters; original source SHA256 covers the complete retained artifact.",
        )
    assert receipt.qualifications == expected_limits
    assert packet.nodes[0].provenance == (
        *original.nodes[0].provenance,
        'Retained workspace provenance: {"a": "first", "z": "last"}',
    )
    assert read_packet(parent.stages_dir) == packet


@requires_project_memory
@pytest.mark.parametrize(
    "tail",
    [
        "\n" * MAX_MARKDOWN_LINES + "[proof]: checks.md",
        '[proof]: checks.md "' + "x" * PACKET_LIMIT_BYTES + '"',
    ],
    ids=["source-over-markdown-limit", "definition-over-packet-limit"],
)
def test_over_budget_reference_lookup_retains_the_verified_excerpt(tmp_path, tail):
    report = "See [proof].\n\n" + "Report detail.\n" * 320 + "\n" + tail + "\n"
    _, _, packet, _, _ = setup_parent(tmp_path, evidence_link=report)

    (receipt,) = packet.evidence
    assert "See [proof]." in receipt.quote
    assert (
        receipt.source_sha256
        == hashlib.sha256(Path(receipt.source_locator).read_bytes()).hexdigest()
    )
    assert not receipt.quote_reference_definitions
    assert any(
        "reference links" in qualification for qualification in receipt.qualifications
    )


@requires_project_memory
def test_missing_invocation_evidence_is_unknown_not_success_proof(tmp_path: Path):
    _config, parent, _packet, _fixtures, _console = setup_parent(
        tmp_path, log_output=False
    )
    clear_packet(parent)
    (parent.stages_dir / "logs/events.ndjson").unlink()
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert any(
        "outcomes are unknown" in value for value in packet.nodes[0].qualifications
    )
    assert all(receipt.kind == "agent_output" for receipt in packet.evidence)
    assert "Agent reports tests passed" not in " ".join(packet.qualifications)


@pytest.mark.parametrize("new_invocations", [False, True])
@requires_project_memory
def test_checkpoint_reuse_distinguishes_mixed_new_work(
    tmp_path: Path, new_invocations: bool
):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    clear_packet(parent)
    node = parent.plan.nodes[0]
    origin = ResumeOrigin(
        source_run_id="archived",
        source_run_key_name="archived-run",
        source_node_id=node.id,
        hydrated_at="2026-01-01T00:00:00Z",
    )
    state_path = parent.stages_dir / node_state_relative_path(node.id)
    state = json.loads(state_path.read_bytes())
    state["resume_origin"] = origin.model_dump(mode="json")
    atomic_write_json(state_path, state)
    manifest_path = parent.stages_dir / "manifests/run.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["resume_source_run_id"] = origin.source_run_id
    manifest["resume_source_run_key_name"] = origin.source_run_key_name
    manifest["resumed_review_checkpoints"] = [
        ReviewCheckpointResumeSummary(
            node_id=node.id,
            source_audit=1,
            source_local_round=1,
            source_phase="reviewers",
            resume_origin=origin,
        ).model_dump(mode="json")
    ]
    atomic_write_json(manifest_path, manifest)
    if new_invocations:
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        assert any(
            "Checkpoint reuse plus new invocations" in value
            for value in packet.nodes[0].provenance
        )
        assert any("archived-run" in value for value in packet.nodes[0].provenance)
    else:
        events = parent.stages_dir / "logs/events.ndjson"
        records = [json.loads(line) for line in events.read_text().splitlines()]
        events.write_text(
            "\n".join(
                json.dumps(record)
                for record in records
                if not record["event_type"].startswith("invocation_")
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        with pytest.raises(NoEligibleEvidence, match="entirely reused"):
            capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)


@requires_project_memory
def test_complete_unit_packing_and_mandatory_context_overflow(tmp_path: Path):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    evidence = tuple(
        evidence_receipt("x" * 4096, parent.plan.run_id).model_copy(
            update={"evidence_id": f"e-{index}"}
        )
        for index in range(20)
    )
    packet = pack_evidence(
        parent.plan,
        "succeeded",
        "2026-01-01T00:00:00Z",
        ("Not verification.",),
        evidence,
        (),
    )
    assert 0 < len(packet.evidence) < len(evidence)
    assert all(len(item.excerpt) == 4096 for item in packet.evidence)
    assert packet.omissions
    assert len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES
    with pytest.raises(ValueError, match="parent_outcome"):
        pack_evidence(parent.plan, "cancelled", packet.captured_at, (), evidence, ())
    with pytest.raises(NoEligibleEvidence, match="Mandatory outcome"):
        pack_evidence(
            parent.plan,
            "failed",
            "2026-01-01T00:00:00Z",
            ("x" * PACKET_LIMIT_BYTES,),
            evidence,
            (),
        )
    metadata = evidence[0].model_copy(update={"kind": "provider_process"})
    with pytest.raises(NoEligibleEvidence, match="work evidence"):
        pack_evidence(parent.plan, "succeeded", packet.captured_at, (), (metadata,), ())
    changed = packet.model_dump(mode="json")
    changed["parent_outcome"] = "failed"
    with pytest.raises(ValueError, match="identity"):
        EvidencePacket.model_validate(changed)


@requires_project_memory
def test_packing_reconsiders_smaller_evidence_after_omission_cost(tmp_path):
    _, parent, _, _, _ = setup_parent(tmp_path)
    large = evidence_receipt("x" * 4096, parent.plan.run_id)
    small = evidence_receipt("correction", parent.plan.run_id).model_copy(
        update={"evidence_id": "e-small"}
    )
    args = (parent.plan, "succeeded", large.captured_at)
    single = pack_evidence(*args, ("x",), (large,), ())
    free = PACKET_LIMIT_BYTES - len(json_bytes(single.model_dump(mode="json")))
    packet = pack_evidence(*args, ("x" * (free + 1),), (large, small), ())
    assert packet.evidence == (small,)
    assert packet.omissions == (
        "node: selected executor agent_output: 1 omitted by packet byte bound.",
    )
    assert len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES


@pytest.mark.parametrize(
    "corruption", ["malformed", "wrong-run", "unknown-event", "wrong-role", "oversized"]
)
def test_structured_events_are_bounded_and_never_best_effort_skipped(
    tmp_path: Path, corruption
):
    logs = tmp_path / "logs"
    logs.mkdir()
    event = {
        "event_type": "invocation_failed",
        "node_id": "node",
        "run_id": "run",
        "timestamp": "2026-01-01T00:00:00Z",
        "task_id": "task",
        "provider": "alpha",
        "role": "executor",
        "round_num": 1,
    }
    if corruption == "wrong-run":
        event["run_id"] = "other"
    elif corruption == "unknown-event":
        event["event_type"] = "unrecognized"
    elif corruption == "wrong-role":
        event["role"] = "system"
    payload = json.dumps(event).encode()
    if corruption == "malformed":
        payload += b"\nnot JSON"
    if corruption == "oversized":
        payload = b" " * (8 * 1024 * 1024 + 1)
    (logs / "events.ndjson").write_bytes(payload)
    evidence = read_invocations(tmp_path, "run")
    assert evidence.limitation is not None
    assert not evidence.events
    failed, qualifications = node_invocation_outcome("node", evidence)
    assert failed is None
    assert "unknown" in qualifications[0]


@requires_project_memory
def test_partial_invocation_failure_is_preserved_despite_completed_node(tmp_path: Path):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    clear_packet(parent)
    events = parent.stages_dir / "logs/events.ndjson"
    records = [json.loads(line) for line in events.read_text().splitlines()]
    failed = next(
        record.copy()
        for record in records
        if record["event_type"] == "invocation_finished"
    )
    failed.update(
        event_type="invocation_failed",
        task_id="second_provider",
        error="partial failure",
    )
    records.append(failed)
    events.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    assert any("1 failed" in value for value in packet.nodes[0].qualifications)
    assert packet.nodes[0].failed_invocations == 1
    assert PARTIAL_VERIFICATION not in packet.model_dump_json()
    failed_source = packet.evidence[0]
    clean_source = evidence_receipt()
    by_id = {item.evidence_id: item for item in (failed_source, clean_source)}
    caveat = (
        "Verify this guidance independently because a contributing invocation failed."
    )
    for source in (failed_source, clean_source):
        candidate = compatible_lesson(
            title="Verification",
            body="Check both backends.",
            evidence_ids=(source.evidence_id,),
        )
        rendered = render_candidate(candidate, by_id, tmp_path / "MEMORY.md")
        assert caveat not in rendered.markdown
        assert "second_provider" not in rendered.markdown


@requires_project_memory
def test_review_status_retains_unresolved_consensus_and_selected_hashes(tmp_path: Path):
    _config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    node = parent.plan.nodes[0]
    provider = node.provider_records[0]
    node = node.model_copy(
        update={
            "id": "stage",
            "provider_records": [
                provider.model_copy(
                    update={
                        "task_id": "executor",
                        "provider": "codex",
                        "role": "executor",
                    }
                ),
                provider.model_copy(
                    update={
                        "task_id": "reviewer",
                        "provider": "claude",
                        "role": "reviewer",
                    }
                ),
            ],
        }
    )
    stage = tmp_path / "stage"
    stage.mkdir()
    create_referenced_outputs(stage)
    payload = valid_status_payload()
    payload.update(consensus_reached=False, continued_after_consensus_exhaustion=True)
    write_status(stage, payload)
    qualifiers = read_review(tmp_path, node).qualifications
    assert "consensus reached: False" in qualifiers[0]
    assert "exhaustion: True" in qualifiers[0]
    assert any("SHA256" in value for value in qualifiers)
    (stage / "review-state/review-loop-status.json").write_bytes(b"invalid")
    assert "unknown" in read_review(tmp_path, node).qualifications[0]


def test_process_receipt_strength_and_missing_provenance(tmp_path: Path):
    assert (
        "unavailable"
        in read_process_evidence(tmp_path, "run").qualifications("node")[0]
    )
    root = tmp_path / "manifests/provider-processes"
    root.mkdir(parents=True)
    payload = {
        "run_state_schema_version": 1,
        "run_id": "run",
        "run_key_name": "run-key",
        "node_id": "node",
        "task_id": "alpha",
        "provider": "alpha",
        "role": "executor",
        "round_num": 1,
        "attempt": 1,
        "pid": 100,
        "hostname": "test",
        "status": "exited",
        "started_at": "2026-01-01T00:00:00Z",
        "exited_at": "2026-01-01T00:01:00Z",
        "returncode": 0,
    }
    atomic_write_json(root / "process.json", payload)
    qualifiers = read_process_evidence(tmp_path, "run").qualifications("node")
    assert "return code 0" in qualifiers[0]
    assert "not proof that tests passed" in qualifiers[0]
    assert "SHA256" in qualifiers[0]
    (root / "broken.json").write_bytes(b"broken")
    assert "unknown" in read_process_evidence(tmp_path, "run").qualifications("node")[0]


def test_process_inventory_stops_at_the_documented_capture_bound(tmp_path: Path):
    root = tmp_path / "manifests/provider-processes"
    root.mkdir(parents=True)
    for index in range(1025):
        (root / f"{index}.json").write_bytes(b"not read once inventory exceeds limit")
    evidence = read_process_evidence(tmp_path, "run")
    assert not evidence.facts
    assert "inventory exceeds capture bound" in evidence.qualifications("node")[0]
