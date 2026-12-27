"""Compact reports preserve advice, recovery text and each lesson's link context."""

from pathlib import Path

import pytest

from crewplane.cli.memory.learning_report import render_learning
from crewplane.core.memory.learning import LearningIdentity, LearningOutcome, Proposal
from crewplane.core.memory.lesson_comparison import LessonComparison, SectionRevision
from crewplane.core.memory.models import PARTIAL_VERIFICATION
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import memory_bullet


def outcome(*proposals, **fields):
    return LearningOutcome(
        identity=LearningIdentity(
            run_id="run",
            artifact_key="key",
            workflow_signature="a" * 64,
            attempt_id="b" * 32,
        ),
        summary_path="/project/.crewplane/execution-stages/run/logs/summary.md",
        receipt_path="/project/.crewplane/execution-results/run/memory-learning.json",
        extraction_status="succeeded",
        extraction_reason_code="completed",
        extraction_reason="Extraction completed",
        proposals=proposals,
        **fields,
    )


def proposal(index=1, **fields):
    return Proposal(
        proposal_id=str(index) * 64,
        title=f"Rule {index}",
        markdown="- Keep the fallback.",
        qualifications=(),
        evidence=(),
        intended_path=f"/project/.crewplane/memory/topic{index}/rules.md",
        **fields,
    )


@pytest.mark.parametrize("for_summary", [True, False])
def test_shared_save_warns_once_outside_guidance_and_leaves_other_saves_alone(
    for_summary,
):
    primary = proposal(1, disposition="saved", actual_paths=("moved.md",)).model_copy(
        update={"qualifications": (PARTIAL_VERIFICATION,)}
    )
    repeat = proposal(
        2, disposition="duplicate", duplicate_of=primary.proposal_id
    ).model_copy(update={"qualifications": (PARTIAL_VERIFICATION,)})
    independent = proposal(
        3, disposition="saved", actual_paths=("other.md",)
    ).model_copy(update={"markdown": "- Require an independent audit."})
    report = render_learning(
        outcome(repeat, primary, independent), for_summary=for_summary
    )
    assert report.count(PARTIAL_VERIFICATION) == 1
    assert f"{primary.markdown}\n\n{PARTIAL_VERIFICATION}" in report
    assert report.index(PARTIAL_VERIFICATION) < report.index(independent.markdown)


@pytest.mark.parametrize("for_summary", [True, False])
def test_formatted_existing_matches_warn_once(for_summary):
    from crewplane.core.memory.lesson_matcher import LessonMatcher
    from crewplane.core.memory.proposal_batch_classifier import ProposalBatchClassifier

    sections = section_markdown("rules.md", b"- Keep the fallback.\n")
    first = proposal().model_copy(update={"qualifications": (PARTIAL_VERIFICATION,)})
    second = proposal(2).model_copy(
        update={
            "markdown": "- Keep the **fallback**.",
            "intended_path": first.intended_path,
        }
    )
    classified = ProposalBatchClassifier(LessonMatcher(sections)).classify(
        (first, second), frozenset()
    )
    assert all(
        p.reason == "already_present" and PARTIAL_VERIFICATION in p.qualifications
        for p in classified
    )
    report = render_learning(outcome(*classified), for_summary=for_summary)
    assert report.count(PARTIAL_VERIFICATION) == 1


@pytest.mark.parametrize("for_summary", [True, False])
def test_exact_and_paraphrased_matches_warn_once(for_summary):
    from crewplane.core.memory.lesson_matcher import LessonMatcher
    from crewplane.core.memory.proposal_batch_classifier import ProposalBatchClassifier

    sections = section_markdown("rules.md", b"- Keep the fallback.\n- Keep backups.\n")
    exact = proposal().model_copy(update={"qualifications": (PARTIAL_VERIFICATION,)})
    paraphrase = exact.model_copy(
        update={
            "proposal_id": "2" * 64,
            "markdown": "- Retain the fallback.",
            "comparison": LessonComparison(
                decision="equivalent", section_ids=(sections[0].identity,)
            ),
        }
    )
    independent = exact.model_copy(
        update={"proposal_id": "3" * 64, "markdown": "- Keep backups."}
    )
    classified = ProposalBatchClassifier(LessonMatcher(sections)).classify(
        (exact, paraphrase, independent), frozenset({sections[0].identity})
    )
    assert all(p.reason == "already_present" for p in classified)
    report = render_learning(outcome(*classified), for_summary=for_summary)
    assert report.count(PARTIAL_VERIFICATION) == 2
    assert all(p.markdown in report for p in classified)


def test_repeated_equivalent_advice_warns_once_for_the_current_rule():
    duplicates = [
        proposal(
            i,
            disposition="duplicate",
            actual_paths=("policy.md",),
            reason="already_present",
            equivalent_section_digest="a" * 64,
        ).model_copy(update={"qualifications": (PARTIAL_VERIFICATION,)})
        for i in (1, 2)
    ]
    assert render_learning(outcome(*duplicates)).count(PARTIAL_VERIFICATION) == 1


def test_saved_report_resolves_same_labels_independently_and_from_original_destination():
    first = proposal(
        1, disposition="saved", actual_paths=("/project/.crewplane/memory/moved.md",)
    ).model_copy(
        update={
            "markdown": memory_bullet(
                'Use [guide][g] and [anchor](#check).\n\n[g]: ../guide.md "First"'
            )
        }
    )
    second = proposal(
        2, disposition="saved", actual_paths=("/project/.crewplane/memory/second.md",)
    ).model_copy(
        update={"markdown": memory_bullet('Read [guide][g].\n\n[g]: other.md "Second"')}
    )
    report = render_learning(outcome(first, second), for_summary=True)
    assert '](<../../../memory/guide.md> "First")' in report
    assert '](<../../../memory/topic2/other.md> "Second")' in report
    assert "](<../../../memory/topic1/rules.md#check>)" in report
    assert "[g]:" not in report and "[guide][g]" not in report
    terminal = render_learning(outcome(first, second))
    assert '](</project/.crewplane/memory/guide.md> "First")' in terminal
    assert '](</project/.crewplane/memory/topic2/other.md> "Second")' in terminal
    assert "](</project/.crewplane/memory/topic1/rules.md#check>)" in terminal


def test_recovery_is_copyable_and_conflict_includes_opposing_rule():
    section = section_markdown("policy.md", b"- Keep the lease until shutdown.\n")[0]
    p = proposal(disposition="unsaved", reason="conflicting_current_memory").model_copy(
        update={
            "markdown": memory_bullet("Release earlier.\n\n```text\nexample\n```"),
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(section.identity,),
                explanation="The new rule releases the lease before shutdown.",
                missing_decision="Which release owns the lease?",
            ),
            "conflicting_sections": (SectionRevision.capture(section),),
        }
    )
    report = render_learning(outcome(p))
    assert "Keep the lease until shutdown." in report
    assert "The new rule releases the lease before shutdown." in report
    assert "Which release owns the lease?" in report
    assert "````markdown\n" + p.markdown + "\n````" in report
    assert "policy.md (line 1)" in report
    assert "Action: resolve the conflict" in report
    assert "Action: add" not in report


@pytest.mark.parametrize("for_summary", [False, True])
def test_cross_target_conflict_includes_both_original_rules(for_summary):
    (disputed,) = section_markdown("policy.md", b"- Run one check.\n")
    (target,) = section_markdown(
        "topic2/rules.md", b"# Checks\n\n- Run three checks.\n"
    )
    conflict = proposal(
        disposition="unsaved",
        reason="conflicting_current_memory",
        conflicting_sections=(SectionRevision.capture(disputed),),
        comparison=LessonComparison(
            decision="conflict",
            section_ids=(disputed.identity,),
            explanation="The check counts disagree.",
            missing_decision="Confirm the approved count.",
        ),
    )
    blocked = proposal(
        2,
        disposition="unsaved",
        reason="conflicting_replacement",
        operation="update",
        target=SectionRevision.capture(target),
    )

    report = render_learning(outcome(conflict, blocked), for_summary=for_summary)

    assert "policy.md (line 1)" in report
    assert disputed.markdown in report
    assert (
        "At extraction, the original bullet was in topic2/rules.md (line 3)" in report
    )
    assert target.markdown in report
    assert "resolve the conflicting decision" in report
    assert "Confirm the approved count." in report
    assert "Action: replace" not in report


@pytest.mark.parametrize("status", ["skipped", "failed"])
def test_unknown_count_is_not_a_successful_zero(status):
    report = outcome().model_copy(
        update={
            "extraction_status": status,
            "extraction_reason_code": "no_eligible_evidence",
            "extraction_reason": "because evidence is unavailable",
        }
    )
    assert report.counts()["validated_extracted_count"] is None
    assert "No new lessons" not in render_learning(report)
    assert "Learning completed. No new lessons." in render_learning(outcome())


def test_only_summary_escapes_diagnostics():
    failed = outcome(
        child_artifact="extract.md",
        reevaluation_failure="check <rule>",
        reevaluation_artifact="check.md",
    ).model_copy(
        update={"extraction_status": "failed", "extraction_reason": "missing <input>"}
    )

    terminal = render_learning(failed)
    summary = render_learning(failed, for_summary=True)

    assert (
        "Learning failed. missing <input>.\nExtractor artifact: extract.md" in terminal
    )
    assert (
        "Reevaluation failed. check <rule>\n\nReevaluation artifact: check.md"
        in terminal
    )
    assert "Learning failed. missing &lt;input&gt;." in summary
    assert "Reevaluation failed. check &lt;rule&gt;" in summary


def test_repeat_of_an_unsaved_lesson_is_not_reported_as_already_present():
    first = proposal(disposition="unsaved", reason="conflicting_current_memory")
    repeat = proposal(2, disposition="duplicate", duplicate_of=first.proposal_id)
    text = render_learning(outcome(first, repeat))
    assert "1 unsaved, 1 repeated proposal." in text
    assert "already present" not in text


def test_repeated_proposals_are_counted_separately_from_unconfirmed_duplicates():
    first = proposal(disposition="unsaved", reason="conflicting_current_memory")
    repeats = [
        proposal(index, disposition="duplicate", duplicate_of=first.proposal_id)
        for index in (2, 3)
    ]
    unconfirmed = proposal(
        4,
        disposition="duplicate",
        reason="already_present",
        verification="agent_reported",
    )

    report = render_learning(outcome(first, *repeats, unconfirmed))

    assert report.count("Verification relies on an agent-reported result.") == 1
    assert (
        "4 proposals. 1 unsaved, 1 duplicate location unconfirmed, 2 repeated proposals."
        in report
    )


def test_mixed_operations_partition_proposals_without_double_counting():
    section = SectionRevision.capture(
        section_markdown("rules.md", b"- Use two checks.\n")[0]
    )
    added = proposal(
        1, disposition="saved", actual_paths=("/project/.crewplane/memory/one.md",)
    )
    updated = proposal(
        2,
        disposition="saved",
        actual_paths=("/project/.crewplane/memory/two.md",),
        operation="update",
        target=section,
    )
    duplicated = proposal(
        3,
        disposition="duplicate",
        duplicate_of=added.proposal_id,
        actual_paths=added.actual_paths,
    )
    unsaved = proposal(4, disposition="unsaved", reason="permission_denied")
    uncertain = proposal(5, disposition="save_unconfirmed")
    result = outcome(added, updated, duplicated, unsaved, uncertain)
    counts = result.counts()
    assert (
        counts["validated_extracted_count"]
        == sum(
            counts[k]
            for k in (
                "added_count",
                "updated_count",
                "duplicate_count",
                "unsaved_count",
                "unconfirmed_count",
            )
        )
        == 5
    )
    text = render_learning(result)
    assert (
        "1 added, 1 updated, 1 unsaved, 1 write unconfirmed, 1 already present" in text
    )
    assert "Rule 3" not in text


@pytest.mark.parametrize("for_summary", [False, True])
@pytest.mark.parametrize("saved", [False, True])
def test_link_expansion_failure_keeps_complete_original_markdown(
    monkeypatch, for_summary, saved
):
    from crewplane.cli.memory import learning_rendering

    markdown = memory_bullet("Use [the full procedure][g].\n\n[g]: guide.md")
    section = SectionRevision.capture(
        section_markdown("policy.md", (markdown + "\n").encode())[0]
    )
    p = proposal(
        disposition="saved" if saved else "unsaved",
        actual_paths=("/project/.crewplane/memory/topic1/rules.md",) if saved else (),
    ).model_copy(
        update={
            "markdown": markdown,
            "conflicting_sections": () if saved else (section,),
        }
    )
    # A source-relative link may expand beyond the renderer budget when rebased
    # to a deeper completion report. The canonical lesson is still usable.
    monkeypatch.setattr(learning_rendering, "MAX_EXPANDED_SECTION_BYTES", 16)
    report = render_learning(outcome(p), for_summary)
    assert "Link-aware display unavailable" in report
    assert markdown in report
    assert "```markdown\n" in report
    assert "1 added" in report if saved else "1 unsaved" in report


@pytest.mark.parametrize("for_summary", [False, True])
@pytest.mark.parametrize(
    "marker", ["<!-- crewplane:lesson -->", "<!-- /crewplane:lesson -->"]
)
def test_saved_report_preserves_literal_wrapper_markers_in_advice(for_summary, marker):
    body = memory_bullet(
        f"Keep the literal `{marker}` marker.\n\n```html\n{marker}\n```"
    )
    p = proposal(
        disposition="saved", actual_paths=("/project/.crewplane/memory/rules.md",)
    )
    p = p.model_copy(update={"markdown": body})
    report = render_learning(outcome(p), for_summary)
    assert f"Saved in {p.actual_paths[0]}\n\n{body}" in report
    assert "### Added" not in report
    assert report.count(marker) == 2


def test_replacement_recovery_shows_each_original_once_outside_copy_conflicts():
    target = SectionRevision.capture(
        section_markdown("topic1/rules.md", b"- Keep the original.\n")[0]
    )
    other = SectionRevision.capture(
        section_markdown("other.md", b"- Keep the other copy.\n")[0]
    )
    blocked = proposal(
        disposition="unsaved",
        operation="update",
        target=target,
        conflicting_sections=(other,),
    )
    first = blocked.model_copy(
        update={"proposal_id": "2" * 64, "conflicting_sections": ()}
    )
    repeat = first.model_copy(update={"proposal_id": "3" * 64})

    report = render_learning(outcome(blocked, first, repeat))

    expected_path = Path("/project/.crewplane/memory/other.md")
    assert f"Current guidance in {expected_path} (line 1)" in report
    assert report.count(target.markdown) == 1
    assert report.index(other.markdown) < report.index(target.markdown)
    assert report.index(target.markdown) < report.index("Original bullet shown above")


def test_later_save_owns_shared_warning_after_recovery():
    shared = {
        "qualifications": (PARTIAL_VERIFICATION,),
        "verification_group_id": "a" * 64,
    }
    unsaved = proposal(disposition="unsaved").model_copy(update=shared)
    saved = proposal(2, disposition="saved", actual_paths=("rules.md",)).model_copy(
        update=shared
    )

    report = render_learning(outcome(unsaved, saved))

    assert report.count(PARTIAL_VERIFICATION) == 1
    assert report.endswith(
        f"Saved in rules.md\n\n{saved.markdown}\n\n{PARTIAL_VERIFICATION}"
    )


def test_delivery_notices_follow_permission_and_publication_order():
    result = outcome(
        permission_issue="interrupted",
        permission_retirement_failed=True,
        delivery_errors=(
            "summary delivery metadata",
            "receipt delivery metadata",
            "receipt finalization",
        ),
        terminal_delivery="failed",
        summary_delivery="finalized",
        receipt_delivery="prepared",
    )

    report = render_learning(result)

    assert (
        report.index("Publication was interrupted")
        < report.index("could not retire old permissions during recovery")
        < report.index("The learning receipt could not be finalized")
    )
    assert report.endswith(
        f"Learning receipt delivery metadata could not be updated at {result.receipt_path}.\n\n"
        f"Learning summary delivery metadata could not be updated at {result.summary_path}.\n\n"
        "Terminal delivery failed.\n\n"
        f"The final report is saved at {result.summary_path}.\n\n"
        f"Summary: {result.summary_path}\n\nReceipt: {result.receipt_path}"
    )


def test_skipped_learning_preserves_dot_directory_in_reason():
    skipped = outcome().model_copy(
        update={
            "extraction_status": "skipped",
            "extraction_reason_code": "unavailable",
            "extraction_reason": "because .crewplane is unavailable.",
        }
    )

    assert render_learning(skipped).endswith(
        "Learning skipped because .crewplane is unavailable."
    )
