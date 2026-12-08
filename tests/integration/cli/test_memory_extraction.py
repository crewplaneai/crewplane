import asyncio
import json
from unittest.mock import Mock

import pytest

from crewplane.cli.memory import learning
from crewplane.cli.memory.learning import learn_from_run
from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.memory.learning import LearningIdentity, classify_candidates
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import lesson_document
from tests.helpers.memory_runtime import (
    extraction_timeout_on_invocation,
    setup_parent,
    write_extraction,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "missing_optional_fixture",
        "valid",
        "conflict",
        "malformed",
        "unknown_evidence",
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
    elif case != "provider_failure":
        document = write_extraction(
            fixtures,
            packet,
            body=body,
            conflicts_with_current_memory=case == "conflict",
        )
        if case == "unknown_evidence":
            text = (
                (fixtures / "extract.md")
                .read_text()
                .replace(document.lessons[0].evidence_ids[0], "SYNTHETIC_PRIVATE_TEST")
            )
            (fixtures / "extract.md").write_bytes(text.encode())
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
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    summary = (parent.stages_dir / "logs/summary.md").read_text()
    assert result is not None
    assert (parent.stages_dir / "manifests/run.json").read_bytes() == before
    assert "SYNTHETIC_PRIVATE_TEST" not in summary + json.dumps(receipt)
    if case in {"empty", "missing_optional_fixture", "duplicate"}:
        assert receipt["duplicate_count"] == int(case == "duplicate")
        assert ("All extracted lessons were already present." in summary) == (
            case == "duplicate"
        )
        assert receipt["extraction_status"] == "succeeded"
        assert receipt["new_proposal_count"] == 0
        assert "No new lesson proposed. 0 new proposals await review." in summary
    elif case in {"valid", "conflict"}:
        assert receipt["new_proposal_count"] == receipt["new_review_items_emitted"] == 1
        assert receipt["saved_count"] == int(case == "valid")
        assert receipt["manual_action_count"] == int(case == "conflict")
        proposal = receipt["proposals"][0]
        assert body in proposal["markdown"]
        assert proposal["markdown"] in summary and packet.evidence[
            0
        ].excerpt in json.dumps(proposal["evidence"], ensure_ascii=False).replace(
            "\\n", "\n"
        )
        assert (proposal["markdown"] in root.read_text()) == (case == "valid")
        if case == "conflict":
            assert proposal["reason"] == "conflicting_current_memory"
    else:
        assert (
            receipt["extraction_reason_code"]
            == {
                "malformed": "invalid_output",
                "unknown_evidence": "invalid_output",
                "timeout": "extractor_timeout",
                "provider_failure": "provider_failure",
                "oversized": "invalid_output",
                "missing_extractor": "missing_extractor",
            }[case]
        )
        assert receipt["new_proposal_count"] is None
        assert "No new lesson proposed." not in summary


@pytest.mark.parametrize(
    ("failing_phase", "reason", "has_child"),
    [
        ("_baseline_context", "evidence_or_artifact_unavailable", False),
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
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert receipt["extraction_reason_code"] == reason
    assert receipt["baseline_id"] == outcome.baseline_id
    assert receipt["child_artifact"] == outcome.child_artifact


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
    topic.write_bytes(f"{heading}\n\n{document.lessons[0].body}\n".encode())

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    assert outcome.counts()["new_proposal_count"] == 0
    assert outcome.counts()["manual_action_count"] == 0
    (proposal,) = outcome.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(topic),)


@pytest.mark.parametrize(
    ("heading", "tags", "flagged", "saved"),
    [
        ("Login sessions", ("Thumbnails",), False, True),
        ("Thumbnails", ("thumbnails",), False, False),
        ("Login sessions", (), False, False),
        ("Project memory", ("Thumbnails",), False, False),
        ("Login sessions", ("Thumbnails",), True, False),
    ],
)
def test_same_lesson_title_in_two_topics(tmp_path, heading, tags, flagged, saved):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    baseline = root.with_name("auth.md")
    original = f"# {heading}\n\n## Expiration\n\nExpire entries after 12 hours.\n"
    baseline.write_bytes(original.encode())
    document = write_extraction(
        fixtures,
        packet,
        title="Expiration",
        body="The thumbnail cache expires entries after 15 minutes.",
        tags=tags,
        conflicts_with_current_memory=flagged,
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    (proposal,) = outcome.proposals
    assert baseline.read_bytes() == original.encode()
    assert (document.lessons[0].body.encode() in root.read_bytes()) is saved
    if saved:
        assert proposal.disposition == "saved"
        assert proposal.actual_paths == (str(root),)
    else:
        assert proposal.disposition == "unsaved"
        assert proposal.reason == "conflicting_current_memory"


def test_same_batch_compares_titles_within_the_proposed_topic(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    lessons = tuple(
        LessonProposal(
            title="Expiration",
            body=body,
            tags=(topic,),
            evidence_ids=(packet.evidence[0].evidence_id,),
        )
        for topic, body in (
            ("Sessions", "Expire idle logins after twelve hours."),
            ("Thumbnails", "Expire thumbnail cache entries after fifteen minutes."),
            ("Sessions", "Expire idle logins after three hours."),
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

    assert [p.disposition for p in outcome.proposals] == ["saved", "saved", "unsaved"]
    assert outcome.proposals[2].reason == "conflicting_current_memory"
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical = root.read_bytes()
    for lesson in lessons[:2]:
        assert lesson.body.encode() in canonical
    assert lessons[2].body.encode() not in canonical

    backups = lessons[0].model_copy(
        update={"tags": ("Backups",), "body": "Keep backups for thirty days."}
    )
    for stored, expected in (
        (canonical, "pending"),
        (canonical.replace(b"Topic: Sessions", b"Topic: Edited"), "unsaved"),
        (canonical.replace(b"# Project memory", b"# Archives"), "unsaved"),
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
        LessonProposal(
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
    expected = ["duplicate", "saved"] if existing else ["saved", "duplicate", "saved"]
    assert [p.disposition for p in outcome.proposals] == expected
    assert outcome.proposals[-2].actual_paths == (str(root),)
    saved = root.read_bytes()
    assert b"Topic: Audit exports" in saved
    assert b"Topic: Temporary uploads" in saved
    assert saved.count(b"Delete entries after 30 days.") == (2 if same_body else 1)
    assert uploads.body.encode() in saved


@pytest.mark.parametrize("heading", ["`invoice_batch_size`", "**invoice_batch_size**"])
def test_formatted_memory_title_blocks_a_conflicting_save(tmp_path, heading):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(
        fixtures,
        packet,
        title="invoice_batch_size",
        body="Use batches of 100 invoices.",
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = (
        f"# Project memory\n\n## {heading}\n\nUse batches of 25 invoices.\n".encode()
    )
    root.write_bytes(original)

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    (proposal,) = outcome.proposals
    assert (proposal.disposition, proposal.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert document.lessons[0].body in proposal.markdown
    assert root.read_bytes() == original


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("Protected `reads`\non replicas\n===========", "Protected reads"),
        ("# `*reads*`", "*reads*"),
        ("# `[manual]`", "[manual]"),
    ],
)
def test_title_formatting_preserves_distinct_lesson_meanings(tmp_path, heading, title):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet, title=title)
    topic = tmp_path / ".crewplane/memory/reads.md"
    topic.write_bytes(
        f"{heading}\n\n{document.lessons[0].body}\n\n[manual]: doc.md\n".encode()
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome is not None
    (proposal,) = outcome.proposals
    assert proposal.disposition == "saved"


@pytest.mark.parametrize(
    "condition,code",
    [
        ("disabled", "learning_disabled"),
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
    if condition == "disabled":
        config.settings.memory.learn = False
    elif condition == "no-participation":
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
