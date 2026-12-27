import asyncio
import json
import sys
from dataclasses import replace
from threading import Event, get_ident
from unittest.mock import AsyncMock, Mock

import pytest
from typer.testing import CliRunner

from crewplane.adapters.invokers.cli_invoker.capabilities import CAPABILITIES
from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
from crewplane.architecture.contracts.checks import CheckObservation
from crewplane.artifacts.memory import snapshot
from crewplane.artifacts.memory.receipts import read_extraction
from crewplane.artifacts.memory.reports import read_outcome
from crewplane.cli.app import app
from crewplane.cli.memory import learning
from crewplane.cli.memory.learning import learn_from_run
from crewplane.core.config import AgentConfig, IntegrationSpec
from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.lesson_comparison import LessonComparison
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.sections import section_markdown
from crewplane.runtime.agent.invocation import loop as invocation_loop
from tests.helpers.memory import (
    compatible_lesson,
    lesson_document,
    write_topic_case_variants,
)
from tests.helpers.memory_publication import save_topic
from tests.helpers.memory_runtime import (
    extraction_timeout_on_invocation,
    protected_read_comparison,
    setup_parent,
    write_extraction,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("interactive", [True, False], ids=["terminal", "redirected"])
def test_failed_extractor_only_shows_provider_text_at_a_terminal(
    tmp_path, monkeypatch, interactive
):
    config, parent, _, _, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(tmp_path, "earlier", "Reads", "Preserve protected project reads.")
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    permissions_before = state.read_bytes()
    root.write_bytes(b"- Preserve protected project reads.\n")
    memory_before = root.read_bytes()
    summary_before = parent.summary_path.read_bytes()
    diagnostic = "Model 'example-7b' is not available."
    (tmp_path / "provider-error.txt").write_bytes(diagnostic.encode())
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    config.agents["alpha"] = AgentConfig(
        cli_cmd=[
            sys.executable,
            "-c",
            "import sys\nfrom pathlib import Path\nsys.stdin.read()\n"
            "sys.stderr.write(Path('provider-error.txt').read_text())\nsys.exit(2)",
        ],
    )
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=interactive))

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.extraction_status == "failed"
    assert diagnostic not in outcome.model_dump_json()
    assert console.file.getvalue().count(diagnostic) == int(interactive)
    assert "Exit code 2" in console.file.getvalue()
    assert root.read_bytes() == memory_before
    assert state.read_bytes() == permissions_before
    assert parent.summary_path.read_bytes() == summary_before
    assert not (parent.results_dir / "memory-learning.json").exists()
    assert not (parent.results_dir / "memory-write.json").exists()
    attempt = read_extraction(parent.stages_dir)
    assert attempt.provider_status == "failed"
    assert attempt.cleanup_confirmed and attempt.lock_released
    assert diagnostic not in attempt.model_dump_json()
    child = parent.stages_dir.parent / attempt.extraction_run_key
    assert diagnostic in (child / "logs/summary.md").read_text()

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    assert "No learning report is retained" in result.output
    assert diagnostic not in result.output
    assert "Learning failed" not in result.output


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "missing_optional_fixture",
        "valid",
        "conflict",
        "malformed",
        "unknown_evidence",
        "empty_evidence",
        "repeated_evidence",
        "unsupported_unknown_evidence",
        "invalid_quote",
        "timeout",
        "provider_failure",
        "missing_extractor",
        "oversized",
        "duplicate",
    ],
)
def test_verified_extraction_and_distinct_per_run_results(tmp_path, monkeypatch, case):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    body = "    protected_read(path)\n    verify_hash(path)\n\nKeep protected project reads."
    before = (parent.stages_dir / "manifests/run.json").read_bytes()
    original_summary = parent.summary_path.read_bytes()
    if case == "empty":
        (fixtures / "extract.md").write_bytes(
            (
                "```crewplane-memory-candidates\n"
                + lesson_document().model_dump_json()
                + "\n```"
            ).encode()
        )
    elif case == "missing_optional_fixture":
        config.settings.integrations.invoker.options["strict_file_mode"] = False
    elif case == "malformed":
        (fixtures / "extract.md").write_bytes(
            b'```crewplane-memory-candidates\n{"secret":"SYNTHETIC_PRIVATE_TEST"}\n```'
        )
    elif case == "invalid_quote":
        root.write_bytes(b"- Use unprotected project reads.\n")
        (section,) = section_markdown(root.name, root.read_bytes())
        write_extraction(
            fixtures,
            packet,
            comparison=LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id=packet.evidence[0].evidence_id,
                authority_quote="SYNTHETIC_PRIVATE_TEST",
            ),
        )
    elif case != "provider_failure":
        document = write_extraction(
            fixtures,
            packet,
            body=body,
            comparison=protected_read_comparison(tmp_path, case == "conflict"),
        )
        if case.endswith("_evidence"):
            payload = document.model_dump(mode="json")
            lesson = payload["lessons"][0]
            if case == "unsupported_unknown_evidence":
                lesson["comparison"] = {"decision": "unsupported"}
            lesson["evidence_ids"] = {
                "empty_evidence": [],
                "repeated_evidence": lesson["evidence_ids"] * 2,
            }.get(case, ["SYNTHETIC_PRIVATE_TEST"])
            (fixtures / "extract.md").write_bytes(
                f"```crewplane-memory-candidates\n{json.dumps(payload)}\n```".encode()
            )
    if case == "oversized":
        write_extraction(fixtures, packet, body="x" * (32 * 1024 + 1))
    if case == "missing_extractor":
        config.settings.memory.extractor = "absent-provider"
    if case == "duplicate":
        candidate = classify_candidates(
            document,
            packet,
            (),
            root,
            LearningIdentity(
                run_id="earlier",
                artifact_key="earlier",
                workflow_signature="a" * 64,
                attempt_id="b" * 32,
            ),
        )[0]
        root.write_text("# Project memory\n\n" + candidate.markdown + "\n")
    if case == "timeout":
        with extraction_timeout_on_invocation(
            monkeypatch, config.settings.memory.extraction_timeout_seconds
        ):
            result = asyncio.run(learn_from_run(config, parent, console))
    else:
        result = asyncio.run(learn_from_run(config, parent, console))
    assert result is not None
    assert (parent.stages_dir / "manifests/run.json").read_bytes() == before
    receipt_path = parent.results_dir / "memory-learning.json"
    failures = {
        "malformed": "invalid_output",
        "unknown_evidence": "invalid_output",
        "empty_evidence": "invalid_output",
        "repeated_evidence": "invalid_output",
        "unsupported_unknown_evidence": "invalid_output",
        "timeout": "extractor_timeout",
        "provider_failure": "provider_failure",
        "oversized": "invalid_output",
        "missing_extractor": "missing_extractor",
    }
    if case == "invalid_quote":
        assert result.proposals[0].reason == "replacement_requires_contiguous_approval"
        assert result.proposals[0].disposition == "unsaved"
        assert root.read_bytes() == b"- Use unprotected project reads.\n"
        return
    if case in failures:
        assert result.extraction_status == "failed"
        assert result.extraction_reason_code == failures[case]
        if failures[case] == "invalid_output":
            attempt = read_extraction(parent.stages_dir)
            assert attempt.provider_status == "succeeded"
            assert attempt.validation_status == "failed"
            assert "SYNTHETIC_PRIVATE_TEST" not in attempt.model_dump_json()
        assert result.counts()["new_proposal_count"] is None
        assert "Learning failed" in console.file.getvalue()
        assert "SYNTHETIC_PRIVATE_TEST" not in console.file.getvalue()
        assert parent.summary_path.read_bytes() == original_summary
        assert not receipt_path.exists()
        return
    assert read_extraction(parent.stages_dir).validation_status == "succeeded"
    receipt = json.loads(receipt_path.read_bytes())
    summary = parent.summary_path.read_text()
    assert "SYNTHETIC_PRIVATE_TEST" not in summary + json.dumps(receipt)
    if case in {"empty", "missing_optional_fixture", "duplicate"}:
        assert receipt["duplicate_count"] == int(case == "duplicate")
        assert ("This lesson already exists in project memory." in summary) == (
            case == "duplicate"
        )
        assert receipt["extraction_status"] == "succeeded"
        assert receipt["new_proposal_count"] == 0
        assert ("Learning completed. No new lessons." in summary) == (
            case != "duplicate"
        )
    else:
        assert receipt["new_proposal_count"] == receipt["new_review_items_emitted"] == 1
        assert receipt["saved_count"] == int(case == "valid")
        assert receipt["manual_action_count"] == int(case == "conflict")
        proposal = receipt["proposals"][0]
        for line in body.splitlines():
            if line.strip():
                assert line.strip() in proposal["markdown"]
                assert line.strip() in summary
        assert proposal["evidence"] == [
            packet.evidence[0].binding().model_dump(mode="json")
        ]
        assert (proposal["markdown"] in root.read_text()) == (case == "valid")
        if case == "conflict":
            assert proposal["reason"] == "conflicting_current_memory"


@pytest.mark.parametrize("disposition", ["saved", "unsaved", "duplicate"])
def test_learning_reports_direct_observations_and_preserves_blocked_test_names(
    tmp_path, disposition
):
    result = "Both publications now show the corrected title."
    target = "tests/test_access_rules.py::test_protected_reads"
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=f"{result} Ran {target}."
    )
    memory_path = tmp_path / ".crewplane/memory/MEMORY.md"
    advice = "Correct both the speaker index and the transcript."
    if disposition == "unsaved":
        memory_path.write_bytes(b"# Project memory\n\nEditorial notes.\n")
    elif disposition == "duplicate":
        memory_path.write_bytes(f"# Project memory\n\n- {advice}\n".encode())
    (answer,) = packet.answers().values()
    document = lesson_document(
        compatible_lesson(
            title="Titles",
            body=advice,
            evidence_ids=(answer.evidence_id,),
            basis="demonstrated_fix",
            required_checks=(
                {"answer_id": answer.evidence_id, "result_quote": result},
            ),
        ),
        compatible_lesson(
            title="Access",
            body="Preserve protected reads.",
            evidence_ids=(answer.evidence_id,),
            basis="demonstrated_fix",
            required_checks=({"answer_id": answer.evidence_id, "target": target},),
        ),
    )
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert read_outcome(parent.results_dir) == outcome
    correction, blocked = outcome.proposals
    assert correction.disposition == disposition
    assert correction.verification == "agent_reported"
    assert blocked.disposition == "unsaved"
    memory = memory_path.read_text()
    assert memory.count(correction.markdown) == int(disposition != "unsaved")
    assert blocked.markdown not in memory
    assert result not in memory and "agent-reported" not in memory
    for report in (console.file.getvalue(), parent.summary_path.read_text()):
        assert report.count("agent-reported result") == 1
        assert target in report


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            "Missing /srv/model\u009bdata/weights.",
            r"Missing /srv/model\u009bdata/weights.",
        ),
        (
            "\x1b[31mModel unavailable\x1b[0m\nTry again.",
            "Model unavailable Try again.",
        ),
        ("", "The extractor provider failed."),
    ],
)
def test_terminal_failure_escapes_provider_controls(
    tmp_path, monkeypatch, detail, expected
):
    config, parent, _, _, console = setup_parent(tmp_path)
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))
    monkeypatch.setattr(
        MockAgentInvoker, "invoke", AsyncMock(side_effect=RuntimeError(detail))
    )

    asyncio.run(learn_from_run(config, parent, console))

    assert expected in console.file.getvalue()
    assert not (parent.results_dir / "memory-learning.json").exists()


def test_classification_resolves_topic_alias_off_loop(tmp_path, monkeypatch):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    topic = tmp_path / ".crewplane/memory/reads.md"
    topic.write_bytes(b"# Reads\n\n- Check access first.\n")
    write_extraction(fixtures, packet, body="Keep [protected reads](READS.md) safe.")
    identity = snapshot.link_identity
    lookups = []

    def record_lookup(project, path):
        if path == "READS.md":
            lookups.append(get_ident())
        return identity(project, path)

    monkeypatch.setattr(snapshot, "link_identity", record_lookup)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert lookups
    assert get_ident() not in lookups
    assert outcome.extraction_status == "succeeded"
    assert read_extraction(parent.stages_dir).validation_status == "succeeded"
    assert read_outcome(parent.results_dir) == outcome


@pytest.mark.race
@pytest.mark.parametrize("validation_status", ["succeeded", "failed"])
def test_cancellation_during_classification_records_validation(
    tmp_path, monkeypatch, validation_status
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    started, release = Event(), Event()

    def classify(document, **kwargs):
        started.set()
        assert release.wait(10)
        if validation_status == "failed":
            raise ValueError("Invalid evidence reference")
        return classify_candidates(document, **kwargs)

    monkeypatch.setattr(learning, "classify_candidates", classify)

    async def cancel_during_classification():
        task = asyncio.create_task(learn_from_run(config, parent, console))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            task.cancel()
            with pytest.raises(TimeoutError):
                async with learning.extraction_attempt(parent.stages_dir):
                    pytest.fail("Attempt lock released during classification")
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with learning.extraction_attempt(parent.stages_dir) as owner:
            assert owner.active

    asyncio.run(cancel_during_classification())
    receipt = read_extraction(parent.stages_dir)
    assert receipt.provider_status == "succeeded"
    assert receipt.validation_status == validation_status
    assert read_outcome(parent.results_dir) is None


@pytest.mark.parametrize("change", ["shift", "edit", "duplicate", "other_path"])
def test_recalled_revision_priority_requires_a_unique_current_match(
    tmp_path, change, monkeypatch
):
    from crewplane.artifacts.memory.evidence import capture_evidence

    _, parent, _, _, _ = setup_parent(tmp_path)
    (selection,) = parent.plan.memory_selections
    original = b"- Freeze invoices.\n"
    frozen = selection.model_copy(
        update={"selected": section_markdown("MEMORY.md", original)}
    )
    plan = parent.plan.model_copy(update={"memory_selections": [frozen]})
    (parent.stages_dir / "manifests/memory/evidence.json").unlink()
    packet = capture_evidence(plan, parent.stages_dir, parent.results_dir)

    path = "other.md" if change == "other_path" else "MEMORY.md"
    updated = {"edit": b"- Freeze invoices monthly.\n", "duplicate": original * 2}
    sections = section_markdown(
        path, b"- Compile diagrams.\n" + updated.get(change, original)
    )
    assert sections[1].identity != frozen.selected[0].identity
    monkeypatch.setattr(learning, "RELEVANT_LESSON_CHAR_LIMIT", 2)
    context, supplied = learning.baseline_context(sections, packet)
    expected = [sections[1].identity] if change == "shift" else []
    assert [item["section_id"] for item in json.loads(context)] == expected
    assert supplied == set(expected)


def test_comparison_prioritizes_current_recalled_revisions_and_uses_only_answers(
    tmp_path,
    monkeypatch,
):
    from crewplane.core.memory.lesson_comparison import revision_digest
    from tests.helpers.memory import evidence_receipt

    _, _, packet, _, _ = setup_parent(tmp_path)
    recalled, hidden, relevant = section_markdown(
        "MEMORY.md",
        b"- Freeze invoices.\n- Check inventory deadlines.\n- Preserve protected reads.\n",
    )
    node = packet.nodes[0].model_copy(
        update={
            "recalled_revisions": (
                (recalled.path, revision_digest(recalled)),
                (recalled.path, "f" * 64),
                (recalled.path, revision_digest(recalled)),
            ),
            "task_scope": ("Check inventory deadlines.",),
        }
    )
    observation = CheckObservation(
        ordinal=1,
        targets=("test_inventory_deadlines",),
        passed=1,
        failed=0,
        skipped=0,
        result="passed",
    )
    check = evidence_receipt(observation.model_dump_json()).model_copy(
        update={"kind": "captured_check", "quote_spans": (), "evidence_id": "private"}
    )
    packet = packet.model_copy(
        update={"nodes": (node,), "evidence": (*packet.evidence, check)}
    )
    monkeypatch.setattr(learning, "RELEVANT_LESSON_CHAR_LIMIT", 250)
    context, supplied = learning.baseline_context((relevant, hidden, recalled), packet)
    assert supplied == {recalled.identity, relevant.identity}
    assert [item["section_id"] for item in json.loads(context)] == [
        recalled.identity,
        relevant.identity,
    ]
    assert hidden.content not in context


def test_small_comparison_supplies_lessons_without_lexical_overlap(tmp_path):
    _, _, packet, _, _ = setup_parent(tmp_path)
    sections = section_markdown(
        "MEMORY.md", b"- Freeze invoices.\n- Preserve backups.\n"
    )
    context, supplied = learning.baseline_context(sections, packet)
    assert supplied == {section.identity for section in sections}
    assert [item["content"] for item in json.loads(context)] == [
        s.content for s in sections
    ]


def test_baseline_context_counts_separator_between_complete_lessons(
    tmp_path, monkeypatch
):
    _, _, packet, _, _ = setup_parent(tmp_path)
    sections = tuple(
        section_markdown(path, b"- Preserve protected reads.\n")[0]
        for path in ("a.md", "b.md")
    )
    lessons = [
        {"section_id": s.identity, "path": s.path, "content": s.content}
        for s in sections
    ]
    limit = len(json.dumps(lessons, separators=(",", ":")))
    monkeypatch.setattr(learning, "RELEVANT_LESSON_CHAR_LIMIT", limit)
    context, supplied = learning.baseline_context(sections, packet)
    assert supplied == {s.identity for s in sections}
    assert json.loads(context) == lessons

    monkeypatch.setattr(learning, "RELEVANT_LESSON_CHAR_LIMIT", limit - 1)
    context, supplied = learning.baseline_context(sections, packet)
    assert supplied == {sections[0].identity}
    assert json.loads(context) == lessons[:1]


@pytest.mark.parametrize("fail_status", [False, True])
def test_failed_extraction_delivers_diagnostic_before_status(
    tmp_path, monkeypatch, fail_status
):
    config, parent, _, _, console = setup_parent(tmp_path)
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))
    monkeypatch.setattr(
        MockAgentInvoker, "invoke", AsyncMock(side_effect=RuntimeError("Unavailable"))
    )
    messages = []
    loop_thread = get_ident()

    def write(message):
        assert get_ident() != loop_thread
        messages.append(message)
        if fail_status and "Learning failed" in message:
            raise BrokenPipeError
        return len(message)

    monkeypatch.setattr(console.file, "write", write)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    diagnostic, status = messages
    assert "Provider output: Unavailable" in diagnostic
    assert "Learning failed" in status
    assert outcome.terminal_delivery == ("failed" if fail_status else "emitted")
    assert read_outcome(parent.results_dir) is None


def test_terminal_probe_failure_preserves_extraction_error_boundary(
    tmp_path, monkeypatch
):
    config, parent, _, _, console = setup_parent(tmp_path)
    monkeypatch.setattr(console.file, "isatty", Mock(side_effect=OSError))
    monkeypatch.setattr(
        MockAgentInvoker, "invoke", AsyncMock(side_effect=RuntimeError("Unavailable"))
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.extraction_reason_code == "evidence_or_artifact_unavailable"
    assert outcome.child_artifact is None
    assert outcome.baseline_id is None
    assert outcome.terminal_delivery == "emitted"
    assert console.file.getvalue().count("Learning failed") == 1
    assert read_outcome(parent.results_dir) is None


@pytest.mark.race
@pytest.mark.parametrize("provider_failure", [False, True])
def test_cancellation_drains_failure_output_before_unlocking(
    tmp_path, monkeypatch, provider_failure
):
    config, parent, _, _, console = setup_parent(tmp_path)
    if provider_failure:
        monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))
        monkeypatch.setattr(
            MockAgentInvoker,
            "invoke",
            AsyncMock(side_effect=RuntimeError("Unavailable")),
        )
    else:
        monkeypatch.setattr(learning, "baseline_context", Mock(side_effect=ValueError))
    flushing, release = Event(), Event()
    loop_thread = get_ident()

    def flush():
        flushing.set()
        assert get_ident() != loop_thread
        assert release.wait(10)

    monkeypatch.setattr(console.file, "flush", flush)

    async def cancel_during_flush():
        task = asyncio.create_task(learn_from_run(config, parent, console))
        try:
            assert await asyncio.to_thread(flushing.wait, 10)
            if provider_failure:
                assert "Provider output: Unavailable" in console.file.getvalue()
                assert "Learning failed" not in console.file.getvalue()
            task.cancel()
            await asyncio.sleep(0)
            with pytest.raises(TimeoutError):
                async with learning.extraction_attempt(parent.stages_dir):
                    pytest.fail("Attempt lock released before flush finished")
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with learning.extraction_attempt(parent.stages_dir) as owner:
            assert owner.active

    asyncio.run(cancel_during_flush())
    output = console.file.getvalue()
    assert output.count("Learning failed") == 1
    if provider_failure:
        assert output.index("Provider output: Unavailable") < output.index(
            "Learning failed"
        )
    assert read_outcome(parent.results_dir) is None


@pytest.mark.race
def test_failed_revalidation_keeps_the_unsaved_outcome(tmp_path, monkeypatch):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    edited = root.read_bytes() + b"\n- Keep the editor's changes.\n"
    prepare = learning.prepare_delivery

    def edit_after_preparation(*args):
        prepared = prepare(*args)
        assert prepared.proposals[0].disposition == "pending"
        root.write_bytes(edited)
        return prepared

    refresh = AsyncMock(side_effect=OSError)
    monkeypatch.setattr(learning, "prepare_delivery", edit_after_preparation)
    monkeypatch.setattr(learning, "fresh_snapshot", refresh)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    refresh.assert_awaited_once()
    (proposal,) = outcome.proposals
    assert (proposal.disposition, proposal.reason) == ("unsaved", "source_changed")
    assert read_outcome(parent.results_dir) == outcome
    assert root.read_bytes() == edited


@pytest.mark.parametrize("progress", ["", "Starting runtime.\nLoading..."])
def test_failed_extractor_retains_exit_code_without_a_useful_message(
    tmp_path, progress
):
    config, parent, _, _, console = setup_parent(tmp_path)
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    config.agents["alpha"] = AgentConfig(
        cli_cmd=[
            sys.executable,
            "-c",
            "import os, sys\nsys.stdin.read()\n"
            "sys.stdout.write(os.environ['EXTRACTOR_PROGRESS'])\nsys.exit(42)",
        ],
        environment={"EXTRACTOR_PROGRESS": progress},
    )

    asyncio.run(learn_from_run(config, parent, console))

    assert "Learning failed. Exit code 42." in console.file.getvalue()
    assert "Loading..." not in console.file.getvalue()
    assert not (parent.results_dir / "memory-learning.json").exists()


@pytest.mark.parametrize(
    ("provider_kind", "diagnostic", "retry_detail"),
    [
        pytest.param(
            "codex",
            "Selected model is at capacity. Please try a different model.",
            "Command output matched retry conditions after 1 retries",
            id="capacity",
        ),
        pytest.param(
            "generic",
            "Quota reached.",
            "Quota retry configured attempt ceiling of 1 reached",
            id="quota",
        ),
    ],
)
def test_learning_preserves_the_final_exit_code_after_retry(
    tmp_path, monkeypatch, provider_kind, diagnostic, retry_detail
):
    config, parent, _packet, _fixtures, console = setup_parent(tmp_path)
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    monkeypatch.setattr(invocation_loop, "sleep", AsyncMock())
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))
    config.agents["alpha"] = AgentConfig(
        cli_cmd=[
            sys.executable,
            "-c",
            "import sys\nfrom pathlib import Path\nsys.stdin.read()\n"
            "marker = Path(sys.argv[1])\n"
            "code = 42 if marker.exists() else 17\nmarker.touch()\n"
            "sys.stderr.write(sys.argv[2])\nsys.exit(code)",
            str(tmp_path / "first-attempt"),
            diagnostic,
        ],
        provider_kind=provider_kind,
        quota_reached_retry_delay_seconds=0,
        quota_retry_max_attempts=1,
    )

    asyncio.run(learn_from_run(config, parent, console))

    assert "Exit code 42" in console.file.getvalue()
    assert diagnostic in console.file.getvalue()
    assert not (parent.results_dir / "memory-learning.json").exists()
    attempt = read_extraction(parent.stages_dir)
    child = parent.stages_dir.parent / attempt.extraction_run_key
    assert retry_detail in (child / "logs/summary.md").read_text()


@pytest.mark.parametrize("callback", ["failure_classifier", "quota_classifier"])
def test_failed_classifier_preserves_the_extractor_exit_code(
    tmp_path, monkeypatch, callback
):
    config, parent, _, _, console = setup_parent(tmp_path)
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    config.agents["alpha"] = AgentConfig(
        cli_cmd=[sys.executable, "-c", "import sys\nsys.stdin.read()\nsys.exit(42)"]
    )
    classifier = Mock(side_effect=RuntimeError("private classifier detail"))
    monkeypatch.setitem(
        CAPABILITIES,
        "generic",
        replace(CAPABILITIES["generic"], **{callback: classifier}),
    )
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))

    asyncio.run(learn_from_run(config, parent, console))

    classifier.assert_called_once()
    assert "Exit code 42" in console.file.getvalue()
    assert "private classifier detail" not in console.file.getvalue()
    assert not (parent.results_dir / "memory-learning.json").exists()


def test_learning_identifies_missing_structured_provider_output(tmp_path, monkeypatch):
    config, parent, _packet, _fixtures, console = setup_parent(tmp_path)
    monkeypatch.setattr(console.file, "isatty", Mock(return_value=True))
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    config.agents["alpha"] = AgentConfig(
        cli_cmd=[sys.executable, "-c", "import sys\nsys.stdin.read()\nprint('{}')"],
        provider_kind="gemini",
    )

    asyncio.run(learn_from_run(config, parent, console))

    assert "missing" in console.file.getvalue()
    assert "Learning failed" in console.file.getvalue()
    assert not (parent.results_dir / "memory-learning.json").exists()


@pytest.mark.parametrize(
    ("failing_phase", "reason", "has_child"),
    [
        ("baseline_context", "evidence_or_artifact_unavailable", False),
        ("classify_candidates", "invalid_output", True),
    ],
)
def test_learning_reports_value_errors_at_their_own_boundary(
    tmp_path, monkeypatch, failing_phase, reason, has_child
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)

    monkeypatch.setattr(learning, failing_phase, Mock(side_effect=ValueError))

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    assert outcome.extraction_status == "failed"
    assert outcome.extraction_reason_code == reason
    assert (outcome.baseline_id is not None) == has_child
    assert (outcome.child_artifact is not None) == has_child
    assert not outcome.proposals
    assert not (parent.results_dir / "memory-learning.json").exists()
    assert b"Learning failed" not in parent.summary_path.read_bytes()


def test_missing_permission_blocks_only_the_replacement(tmp_path):
    from crewplane.artifacts.memory.reports import read_outcome
    from tests.helpers.memory import replacement_decision

    old = "Require one reviewer."
    new = "Require two reviewers."
    decision = replacement_decision(old, new)
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=f"\n{decision}"
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = f"# Project memory\n\n- {old}\n".encode()
    root.write_bytes(original)
    (section,) = section_markdown(root.name, original)
    evidence = next(item for item in packet.evidence if decision in item.quote)
    update = LessonProposal(
        basis="adopted_decision",
        title="Review policy",
        body=new,
        evidence_ids=(evidence.evidence_id,),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id=evidence.evidence_id,
            authority_quote=decision,
        ),
    )
    addition = compatible_lesson(
        title="Protected reads",
        body="Preserve protected reads.",
        evidence_ids=(evidence.evidence_id,),
    )
    document = lesson_document(update, addition)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.extraction_status == "succeeded"
    assert read_outcome(parent.results_dir) == outcome
    blocked, saved = outcome.proposals
    assert (blocked.disposition, blocked.reason) == (
        "unsaved",
        "replacement_permission_unavailable",
    )
    assert blocked.markdown in parent.summary_path.read_text()
    assert saved.disposition == "saved"
    assert root.read_bytes() == original + f"\n- {addition.body}\n".encode()


@pytest.mark.race
@pytest.mark.parametrize("change", ["lost", "reissued"])
def test_update_is_bound_to_permission_observed_before_extraction(
    tmp_path, monkeypatch, change
):
    from crewplane.artifacts.memory.permissions import Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from tests.helpers.memory import replacement_decision

    old = "Require one reviewer."
    new = "Require two reviewers."
    decision = replacement_decision(old, new)
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=decision
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    initial = root.read_bytes()
    save_topic(tmp_path, "original", None, old)
    original = root.read_bytes()
    baseline = capture_snapshot(tmp_path)
    section = baseline.lesson_matcher.sections[-1]
    (entry,) = Permissions.read(baseline).entries
    evidence = next(item for item in packet.evidence if decision in item.quote)
    document = lesson_document(
        LessonProposal(
            basis="adopted_decision",
            title="Reviews",
            body=new,
            evidence_ids=(evidence.evidence_id,),
            comparison=LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id=evidence.evidence_id,
                authority_quote=decision,
            ),
        )
    )
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction
    calls = []

    async def change_permissions(*args):
        assert entry.issuance_id not in str(args[-1])
        calls.append(1)
        result = await extract(*args)
        if change == "lost":
            (tmp_path / ".crewplane/memory-state/permissions.json").unlink()
        else:
            root.write_bytes(initial)
            await asyncio.to_thread(save_topic, tmp_path, "reissued", None, old)
        assert root.read_bytes() == original
        return result

    monkeypatch.setattr(learning, "execute_extraction", change_permissions)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert calls == [1]
    assert outcome.proposals[0].permission_id == entry.issuance_id
    assert outcome.proposals[0].disposition == "unsaved"
    assert root.read_bytes() == original
    if change == "lost":
        assert not Permissions.read(baseline).entries
    else:
        (current,) = Permissions.read(baseline).entries
        assert current.issuance_id != entry.issuance_id
        assert current.revision == entry.revision


@pytest.mark.race
@pytest.mark.parametrize(
    "change",
    ["removed", "edited", "ambiguous", "duplicate", "pending", "reissued", "failed"],
)
def test_restoration_during_extraction_retires_only_observed_grants(
    tmp_path, monkeypatch, change
):
    from crewplane.artifacts.memory.permissions import Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(tmp_path, "independent", None, "Keep audit logs.")
    initial = root.read_bytes()
    old = "Require one reviewer."
    save_topic(tmp_path, "original", None, old)
    original = root.read_bytes()
    before = capture_snapshot(tmp_path)
    kept, lost = Permissions.read(before).entries
    if change == "edited":
        root.write_bytes(original.replace(b"one reviewer", b"two reviewers"))
    elif change == "ambiguous":
        root.write_bytes(original + f"\n- {old}\n".encode())
    else:
        root.write_bytes(initial)
    if change == "duplicate":
        write_extraction(fixtures, packet, body="Keep audit logs.")
    elif change == "pending":
        write_extraction(fixtures, packet)
    elif change != "failed":
        empty = lesson_document().model_dump_json()
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{empty}\n```".encode()
        )
    extract = learning.execute_extraction

    async def restore_during_extraction(*args):
        assert lost.issuance_id not in args[-1]
        result = await extract(*args)
        if change == "reissued":
            await asyncio.to_thread(save_topic, tmp_path, "fresh", None, old)
        else:
            root.write_bytes(original)
        return result

    monkeypatch.setattr(learning, "execute_extraction", restore_during_extraction)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert root.read_bytes() == original
    if change == "duplicate":
        assert outcome.proposals[0].disposition == "duplicate"
    elif change == "pending":
        assert outcome.proposals[0].disposition == "unsaved"
    else:
        assert not outcome.proposals
    entries = Permissions.read(capture_snapshot(tmp_path)).entries
    if change == "failed":
        assert outcome.extraction_status == "failed"
        assert entries == (kept, lost)
        return
    assert outcome.extraction_status == "succeeded"
    assert outcome.permission_issue is None
    assert not outcome.permission_retirement_failed
    if change == "reissued":
        other, fresh = entries
        assert other == kept
        assert fresh.revision == lost.revision
        assert fresh.issuance_id != lost.issuance_id
    else:
        assert entries == (kept,)


def test_empty_extraction_preserves_retirement_warning_in_history(
    tmp_path, monkeypatch
):
    config, parent, _, fixtures, console = setup_parent(tmp_path)
    save_topic(tmp_path, "original", None, "Require one checksum.")
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    grants = state.read_bytes()
    edited = root.read_bytes().replace(b"one checksum", b"three checksums")
    root.write_bytes(edited)
    lock = root.with_name(".writer.lock")
    lock.unlink()
    lock.mkdir()
    empty = lesson_document().model_dump_json()
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{empty}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.extraction_status == "succeeded"
    assert not outcome.proposals
    assert read_outcome(parent.results_dir).permission_retirement_failed
    monkeypatch.chdir(tmp_path)
    reopened = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert reopened.exit_code == 0, reopened.output
    for report in (
        console.file.getvalue(),
        parent.summary_path.read_text(),
        reopened.output,
    ):
        assert "could not retire old permissions" in report
    assert root.read_bytes() == edited
    assert state.read_bytes() == grants


def test_unreadable_local_permissions_leave_extraction_and_reporting_available(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory.permissions import Permissions

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    before = root.read_bytes()
    monkeypatch.setattr(Permissions, "read", Mock(side_effect=PermissionError))
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.permission_issue == "unavailable"
    assert outcome.proposals[0].disposition == "unsaved"
    assert outcome.extraction_status == "succeeded"
    assert parent.outcome == "succeeded"
    assert read_outcome(parent.results_dir) == outcome
    for rendered in [console.file.getvalue(), parent.summary_path.read_text()]:
        assert "permissions.json" in rendered
        assert outcome.proposals[0].markdown in rendered
    assert root.read_bytes() == before


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("# Protected reads", "Protected reads"),
        ("Protected reads\n===============", "Protected reads"),
        ("# Protected `reads`", "Protected reads"),
        ("# **Protected reads**", "Protected reads"),
        ("# Protected reads", "Protected *reads*"),
    ],
)
def test_identical_lesson_in_a_top_level_topic_is_a_duplicate(tmp_path, heading, title):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet, title=title)
    topic = tmp_path / ".crewplane/memory/reads.md"
    topic.write_bytes(f"{heading}\n\n- {document.lessons[0].body}\n".encode())

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    assert outcome.counts()["new_proposal_count"] == 0
    assert outcome.counts()["manual_action_count"] == 0
    (proposal,) = outcome.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(topic),)


@pytest.mark.parametrize(
    ("heading", "tags"),
    [
        ("Login sessions", ("Thumbnails",)),
        ("Thumbnails", ("thumbnails",)),
        ("Login sessions", ()),
        ("Project memory", ("Thumbnails",)),
    ],
)
def test_same_lesson_title_in_two_topics(tmp_path, heading, tags):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    baseline = root.with_name("auth.md")
    original = f"# {heading}\n\n- Expire login sessions after 12 hours.\n"
    baseline.write_bytes(original.encode())
    document = write_extraction(
        fixtures,
        packet,
        title="Expiration",
        body="The thumbnail cache expires entries after 15 minutes.",
        tags=tags,
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert baseline.read_bytes() == original.encode()
    (proposal,) = outcome.proposals
    assert proposal.disposition == "saved"
    assert proposal.actual_paths == (str(root),)
    assert document.lessons[0].body.encode() in root.read_bytes()


def test_same_title_and_topic_do_not_override_rule_comparison(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    lessons = tuple(
        LessonProposal(
            basis="adopted_decision",
            title="Expiration",
            body=body,
            tags=(topic,),
            evidence_ids=(packet.evidence[0].evidence_id,),
            comparison=LessonComparison(decision="compatible"),
        )
        for topic, body in (
            ("Sessions", "Expire idle logins after twelve hours."),
            ("Thumbnails", "Expire thumbnail cache entries after fifteen minutes."),
            ("Sessions", "Send a notice before expiring idle logins."),
        )
    )
    (fixtures / "extract.md").write_bytes(
        (
            "```crewplane-memory-candidates\n"
            + lesson_document(*lessons).model_dump_json()
            + "\n```\n"
        ).encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert [p.disposition for p in outcome.proposals] == ["saved", "saved", "saved"]
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical = root.read_bytes()
    for lesson in lessons:
        assert lesson.body.encode() in canonical

    backups = lessons[0].model_copy(
        update={"tags": ("Backups",), "body": "Keep backups for thirty days."}
    )
    for stored, expected in (
        (canonical, "pending"),
        (canonical.replace(b"Topic: Sessions", b"Topic: Edited"), "pending"),
        (canonical.replace(b"# Project memory", b"# Archives"), "pending"),
    ):
        (later,) = classify_candidates(
            lesson_document(backups),
            packet,
            section_markdown(root.name, stored),
            root,
            outcome.identity,
        )
        assert later.disposition == expected


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("same_body", [False, True])
def test_untagged_duplicate_does_not_hide_a_distinct_topic(
    tmp_path, existing, same_body
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    audit, uploads = (
        compatible_lesson(
            title="Retention",
            body="Delete entries after 30 days.",
            tags=(topic,),
            evidence_ids=(packet.evidence[0].evidence_id,),
        )
        for topic in ("Audit exports", "Temporary uploads")
    )
    if existing:
        (stored,) = classify_candidates(
            lesson_document(audit),
            packet,
            (),
            root,
            LearningIdentity(
                run_id="earlier",
                artifact_key="earlier",
                workflow_signature="a" * 64,
                attempt_id="b" * 32,
            ),
        )
        with root.open("ab") as memory:
            memory.write(("\n" + stored.markdown + "\n").encode())
    if not same_body:
        uploads = uploads.model_copy(update={"body": "Delete entries after 2 days."})
    untagged = audit.model_copy(update={"tags": ()})
    lessons = (untagged, uploads) if existing else (audit, untagged, uploads)
    document = lesson_document(*lessons)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```\n".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    expected = ["duplicate", "duplicate" if same_body else "saved"]
    if not existing:
        expected.insert(0, "saved")
    assert [p.disposition for p in outcome.proposals] == expected
    assert outcome.proposals[-2].actual_paths == (str(root),)
    saved = root.read_bytes()
    assert b"Topic: Audit exports" not in saved
    assert b"Topic: Temporary uploads" not in saved
    assert saved.count(b"Delete entries after 30 days.") == 1
    assert uploads.body.encode() in saved


@pytest.mark.parametrize("conflict_first", [False, True])
@pytest.mark.parametrize("quantity", ["100", "**100**"])
def test_matching_compatible_addition_cannot_hide_explicit_conflict(
    tmp_path, conflict_first, quantity
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = b"# Project memory\n\n- Use batches of 25 invoices.\n"
    root.write_bytes(original)
    (section,) = section_markdown(root.name, original)
    compatible = compatible_lesson(
        title="Change invoice batch size",
        body=f"Use batches of {quantity} invoices.",
        evidence_ids=(packet.evidence[0].evidence_id,),
    )
    conflict = compatible.model_copy(
        update={
            "body": "Use batches of 100 invoices.",
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(section.identity,),
                explanation="The proposed batch size differs from the current limit.",
                missing_decision="Approve or reject raising the invoice batch size.",
            ),
        }
    )
    proposals = (conflict, compatible) if conflict_first else (compatible, conflict)
    document = lesson_document(*proposals)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    addition, blocked = outcome.proposals[::-1] if conflict_first else outcome.proposals
    assert addition.duplicate_of == blocked.proposal_id
    assert (blocked.disposition, blocked.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert blocked.comparison.missing_decision in parent.summary_path.read_text()
    assert root.read_bytes() == original


@pytest.mark.race
@pytest.mark.parametrize("conflict_first", [False, True])
def test_topic_replaced_during_extraction_cannot_hide_conflict(
    tmp_path, monkeypatch, conflict_first
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    comparison = protected_read_comparison(tmp_path, True)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    addition = compatible_lesson(
        title="Protected reads",
        body="Follow [policy](checks.md#rollback) for protected reads.",
        evidence_ids=(packet.evidence[0].evidence_id,),
    )
    conflict = addition.model_copy(
        update={
            "body": addition.body.replace("checks.md", "CHECKS.md"),
            "comparison": comparison,
        }
    )
    independent = addition.model_copy(update={"body": "Preserve release logs."})
    disputed = (conflict, addition) if conflict_first else (addition, conflict)
    document = lesson_document(*disputed, addition, independent)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction

    async def replace_during_extraction(*args):
        staged.replace(topic)
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", replace_during_extraction)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert read_outcome(parent.results_dir) == outcome
    first, second, repeat, saved = outcome.proposals
    blocked, matching = (first, second) if conflict_first else (second, first)
    assert blocked.reason == "conflicting_current_memory"
    assert matching.duplicate_of == repeat.duplicate_of == blocked.proposal_id
    assert saved.disposition == "saved"
    data = root.read_bytes()
    assert b"Use unprotected project reads." in data
    assert b"policy" not in data
    assert independent.body.encode() in data


@pytest.mark.race
@pytest.mark.parametrize("failure", ["permissions", "preparation"])
def test_failed_preparation_rechecks_independent_conflict(
    tmp_path, monkeypatch, failure
):
    from tests.helpers.memory import replacement_decision

    old = "Require one reviewer."
    new = "Require two reviewers."
    decision = replacement_decision(old, new)
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=decision
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(tmp_path, "original", None, old)
    comparison = protected_read_comparison(tmp_path, True)
    section = section_markdown(root.name, root.read_bytes())[0]
    evidence = next(item for item in packet.evidence if decision in item.quote)
    update = LessonProposal(
        basis="adopted_decision",
        title="Review policy",
        body=new,
        evidence_ids=(evidence.evidence_id,),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id=evidence.evidence_id,
            authority_quote=decision,
        ),
    )
    conflict = LessonProposal(
        basis="adopted_decision",
        title="Protected reads",
        body="Keep protected project reads.",
        evidence_ids=(evidence.evidence_id,),
        comparison=comparison,
    )
    document = lesson_document(update, conflict)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    changed = root.read_bytes().replace(b"unprotected", b"restricted")
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    extract = learning.execute_extraction

    async def edit_after_extraction(*args):
        result = await extract(*args)
        root.write_bytes(changed)
        if failure == "permissions":
            state.write_bytes(b"{")
        return result

    if failure == "preparation":
        monkeypatch.setattr(learning, "prepare_publication", Mock(side_effect=OSError))
    monkeypatch.setattr(learning, "execute_extraction", edit_after_extraction)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert root.read_bytes() == changed
    assert read_outcome(parent.results_dir) == outcome
    blocked, reported = outcome.proposals
    assert blocked.disposition == "unsaved"
    if failure == "permissions":
        assert state.read_bytes() == b"{"
        assert outcome.permission_issue == "unavailable"
        assert blocked.reason == "permissions_unavailable"
    else:
        assert blocked.reason == "publication_preparation_failed"
    assert reported.reason == "conflicting_current_memory"
    for report in (parent.summary_path.read_text(), console.file.getvalue()):
        assert "Guidance at extraction" in report
        assert "Current guidance" not in report


@pytest.mark.race
@pytest.mark.parametrize("edited", [False, True], ids=["shifted", "changed"])
def test_conflict_only_report_checks_the_rule_again_after_extraction(
    tmp_path, monkeypatch, edited
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    comparison = protected_read_comparison(tmp_path, True)
    write_extraction(fixtures, packet, comparison=comparison)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    changed = root.read_bytes().replace(b"- Use", b"- Log reads.\n\n- Use")
    if edited:
        changed = changed.replace(b"unprotected", b"restricted")
    extract = learning.execute_extraction

    async def edit_after_extraction(*args):
        result = await extract(*args)
        root.write_bytes(changed)
        return result

    monkeypatch.setattr(learning, "execute_extraction", edit_after_extraction)
    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert root.read_bytes() == changed
    assert read_outcome(parent.results_dir) == outcome
    (proposal,) = outcome.proposals
    assert proposal.disposition == "unsaved"
    assert proposal.comparison == comparison
    (reported,) = proposal.conflicting_sections
    current = section_markdown(root.name, changed)[-1]
    for report in (parent.summary_path.read_text(), console.file.getvalue()):
        assert proposal.markdown in report
        assert comparison.missing_decision in report
        if edited:
            assert reported.section_id == comparison.section_ids[0]
            assert "Guidance at extraction" in report
            assert "Current guidance" not in report
        else:
            assert reported.section_id == current.identity
            assert f"Current guidance in {root} (line {current.line})" in report


@pytest.mark.parametrize("verb", ["See", "Consult"], ids=["exact", "paraphrased"])
def test_repaired_duplicate_keeps_its_location_and_original_owner(
    tmp_path, monkeypatch, verb
):
    from crewplane.artifacts.memory.permissions import Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot

    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link="See the read policy instructions. Run the smoke test."
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(
        tmp_path, "prior", "Reads", "Protect reads.\n\n## Read policy\n\nLog reads."
    )
    save_topic(tmp_path, "rule", None, "See [instructions](#read-policy).")
    root.with_name("reads.md").write_bytes(b"# Reads\n")
    rule = section_markdown(root.name, root.read_bytes())[-1]
    evidence_ids = (packet.evidence[0].evidence_id,)
    document = lesson_document(
        LessonProposal(
            basis="adopted_decision",
            title="Read policy",
            body=f"{verb} [instructions](#read-policy).",
            evidence_ids=evidence_ids,
            comparison=LessonComparison(
                decision="equivalent", section_ids=(rule.identity,)
            ),
        ),
        compatible_lesson(
            title="Checks", body="Run the smoke test.", evidence_ids=evidence_ids
        ),
    )
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.organization_status == "succeeded"
    duplicate, addition = outcome.proposals
    assert addition.disposition == "saved"
    assert duplicate.disposition == "duplicate"
    assert duplicate.actual_paths == (str(root),)
    current = capture_snapshot(tmp_path)
    repaired, _ = current.sections_by_path[root.name]
    assert "[instructions](reads.md#read-policy)" in repaired.markdown
    assert repaired.identity in Permissions.read(current).matching(current)
    assert duplicate.markdown == f"- {verb} [instructions](#read-policy)."
    assert duplicate.organized_markdown == repaired.markdown
    assert read_outcome(parent.results_dir) == outcome

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    search = runner.invoke(app, ["memory", "search", "instructions"])
    assert search.exit_code == 0, search.output
    root.write_bytes(b"# Edited after publication\n")
    reopened = runner.invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert reopened.exit_code == 0, reopened.output
    for report in (
        console.file.getvalue(),
        parent.summary_path.read_text(),
        search.output,
        reopened.output,
    ):
        assert "reads.md#read-policy" in report
        assert "MEMORY.md#read-policy" not in report


def test_conflict_report_follows_a_filed_rule_and_a_shifted_root_rule(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(
        tmp_path,
        "prior",
        "Reads",
        "Use [protected reads](policy.md).\n\n## Read policy\n\nLog each request.",
    )
    root.write_bytes(
        root.read_bytes()
        + b"\n- Protect reads on replicas too.\n\n- See [instructions](#read-policy).\n"
    )
    destination = root.parent / "topics/reads.md"
    destination.parent.mkdir()
    destination.write_bytes(b"- Log failed reads.\n")
    original = section_markdown(root.name, root.read_bytes())
    comparison = LessonComparison(
        decision="conflict",
        section_ids=tuple(section.identity for section in original),
        explanation="Both rules require protected reads.",
        missing_decision="Decide whether to allow unprotected reads.",
    )
    evidence_ids = (packet.evidence[0].evidence_id,)
    document = lesson_document(
        LessonProposal(
            basis="adopted_decision",
            title="Read policy",
            body="Allow unprotected reads.",
            evidence_ids=evidence_ids,
            comparison=comparison,
        ),
        compatible_lesson(
            title="Checks", body="Run the smoke test.", evidence_ids=evidence_ids
        ),
    )
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.organization_status == "succeeded"
    conflict, addition = outcome.proposals
    assert addition.disposition == "saved"
    assert conflict.comparison == comparison
    _, moved = section_markdown("topics/reads.md", destination.read_bytes())
    shifted, repaired, _ = section_markdown(root.name, root.read_bytes())
    assert "[instructions](topics/reads.md#read-policy)" in repaired.markdown
    assert "[protected reads](../policy.md)" in moved.markdown
    assert shifted.markdown == original[1].markdown
    assert tuple(s.section_id for s in conflict.conflicting_sections) == (
        moved.identity,
        shifted.identity,
        repaired.identity,
    )
    for report in (parent.summary_path.read_text(), console.file.getvalue()):
        assert f"{destination} (line {moved.line})" in report
        assert f"{root} (line {shifted.line})" in report
        assert f"{root} (line {repaired.line})" in report
        assert "reads.md#read-policy" in report
        assert "Use [protected reads](" in report
        assert shifted.markdown in report
        assert conflict.markdown in report
        assert comparison.missing_decision in report


@pytest.mark.parametrize("heading", ["`invoice_batch_size`", "**invoice_batch_size**"])
def test_formatted_memory_title_blocks_a_conflicting_save(tmp_path, heading):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/invoices.md"
    original = (
        f"# Project memory\n\n- For {heading}, use batches of 25 invoices.\n".encode()
    )
    root.write_bytes(original)
    (current,) = section_markdown(root.name, original)
    document = write_extraction(
        fixtures,
        packet,
        title="invoice_batch_size",
        body="Use batches of 100 invoices.",
        comparison=LessonComparison(
            decision="conflict",
            section_ids=(current.identity,),
            explanation="The proposed batch size exceeds the current limit.",
            missing_decision="Decide the invoice batch size.",
        ),
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    (proposal,) = outcome.proposals
    assert (proposal.disposition, proposal.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert document.lessons[0].body in proposal.markdown
    summary = parent.summary_path.read_text()
    assert f"{root} (line {current.line})" in summary
    assert "The proposed batch size exceeds the current limit." in summary
    assert "Decide the invoice batch size." in summary
    assert proposal.markdown in summary
    assert "Action: add" not in summary
    assert root.read_bytes() == original


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("Protected `reads`\non replicas\n===========", "Protected reads"),
        ("# `*reads*`", "*reads*"),
        ("# `[manual]`", "[manual]"),
    ],
)
def test_display_title_formatting_does_not_prevent_duplicate(tmp_path, heading, title):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet, title=title)
    topic = tmp_path / ".crewplane/memory/reads.md"
    topic.write_bytes(
        f"{heading}\n\n- {document.lessons[0].body}\n\n[manual]: doc.md\n".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    (proposal,) = outcome.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(topic),)


def test_disabled_memory_does_not_start_a_learning_attempt(tmp_path):
    from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

    config, parent, _, _, console = setup_parent(tmp_path)
    config.settings.memory.enabled = False
    before = filesystem_snapshot(tmp_path)
    output = console.file.getvalue()

    assert asyncio.run(learn_from_run(config, parent, console)) is None
    assert console.file.getvalue() == output
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "condition,code",
    [
        ("no-participation", "no_participating_node"),
        ("no-evidence", "no_eligible_evidence"),
        ("changed-source", "baseline_unavailable"),
    ],
)
def test_skipped_pass_records_reason_without_invoking_extractor(
    tmp_path, monkeypatch, condition, code
):
    from dataclasses import replace
    from unittest.mock import Mock

    from crewplane.cli.memory import learning

    config, parent, _, _, console = setup_parent(tmp_path)
    extractor = Mock(
        side_effect=AssertionError("Skipped extraction invoked a provider")
    )
    monkeypatch.setattr(learning, "execute_extraction", extractor)
    if condition == "no-participation":
        parent = replace(
            parent,
            plan=parent.plan.model_copy(update={"default_memory_extractor": None}),
        )
    elif condition == "no-evidence":
        monkeypatch.setattr(
            learning,
            "capture_evidence",
            Mock(side_effect=learning.NoEligibleEvidence("none")),
        )
    else:
        (tmp_path / ".crewplane/memory/MEMORY.md").write_bytes(b"\xff")
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "skipped"
    assert (
        outcome.extraction_reason_code == code
        and outcome.counts()["new_proposal_count"] is None
    )
    assert "No new lesson proposed." not in console.file.getvalue()
    extractor.assert_not_called()
