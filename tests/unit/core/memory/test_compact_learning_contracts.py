"""Semantic decisions, compact advice and local format contracts."""

import json
from itertools import permutations
from pathlib import Path

import pytest

from crewplane.cli.memory.learning_report import render_learning
from crewplane.core.memory.candidates import LessonProposal, parse_candidates
from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
)
from crewplane.core.memory.lesson_comparison import LessonComparison
from crewplane.core.memory.lesson_inline import inline_parts
from crewplane.core.memory.lesson_matcher import LessonMatcher
from crewplane.core.memory.markdown import parse_markdown
from crewplane.core.memory.models import PARTIAL_VERIFICATION, digest_payload
from crewplane.core.memory.packets import PacketContents
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.sections import section_markdown
from crewplane.version import SCHEMA_VERSION
from tests.helpers.memory import (
    LIST_ITEM_PREFIXES,
    REMINDER_CASES,
    compatible_lesson,
    evidence_receipt,
    initialize_memory,
    lesson_document,
    memory_bullet,
    replacement_decision,
    write_memory_directory_variant,
    write_topic_case_variants,
)
from tests.helpers.platforms import requires_project_memory


@pytest.fixture
def identity():
    return LearningIdentity(
        run_id="run",
        artifact_key="run",
        workflow_signature="a" * 64,
        attempt_id="b" * 32,
    )


@pytest.mark.parametrize("kind", ["framework_outcome", "provider_process"])
def test_metadata_alone_cannot_support_a_lesson(identity, kind):
    packet = packet_for(identity)
    packet = packet.model_copy(
        update={"evidence": (packet.evidence[0].model_copy(update={"kind": kind}),)}
    )
    candidate = compatible_lesson(
        title="Staging", body="Keep backups.", evidence_ids=("e-0",)
    )
    with pytest.raises(ValueError, match="work evidence"):
        classify_candidates(
            lesson_document(candidate), packet, (), Path("/project/MEMORY.md"), identity
        )


def test_mixed_metadata_and_work_citations_keep_only_contributing_warnings(identity):
    from crewplane.core.memory.packets import NodeEvidenceContext

    packet = packet_for(identity, rounds=3)
    agent, metadata, unrelated = packet.evidence
    packet = packet.model_copy(
        update={
            "evidence": (
                agent,
                metadata.model_copy(update={"kind": "framework_outcome"}),
                unrelated.model_copy(update={"node_id": "failed"}),
            ),
            "nodes": (
                NodeEvidenceContext(
                    node_id="failed",
                    task_scope=(),
                    provenance=(),
                    failed_invocations=1,
                    qualifications=(),
                ),
            ),
        }
    )
    candidate = compatible_lesson(
        title="Staging", body="Keep backups.", evidence_ids=("e-0", "e-1")
    )
    with pytest.raises(ValueError, match="Unknown"):
        classify_candidates(
            lesson_document(candidate), packet, (), Path("/project/MEMORY.md"), identity
        )
    (proposal,) = classify_candidates(
        lesson_document(candidate.model_copy(update={"evidence_ids": ("e-0",)})),
        packet,
        (),
        Path("/project/MEMORY.md"),
        identity,
    )
    assert PARTIAL_VERIFICATION not in proposal.qualifications


def test_check_cannot_authorize_a_replacement_even_with_an_exact_quote(identity):
    from crewplane.architecture.contracts.checks import CheckObservation

    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    observation = CheckObservation(
        result="passed", ordinal=1, passed=1, failed=0, skipped=0
    )
    packet = packet_for(identity, text=observation.model_dump_json())
    check = packet.evidence[0].model_copy(
        update={"kind": "captured_check", "attempt": 1, "quote_spans": ()}
    )
    candidate = compatible_lesson(
        title="Staging",
        body="Keep two backups.",
        evidence_ids=("e-0",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id="e-0",
            authority_quote=check.excerpt,
        ),
    )
    with pytest.raises(ValueError, match="Unknown"):
        classify_candidates(
            lesson_document(candidate),
            packet.model_copy(update={"evidence": (check,)}),
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )


def test_partial_failure_never_changes_saved_advice(identity):
    candidate = compatible_lesson(
        title="Staging", body="Keep backups.", evidence_ids=("e-0",)
    )
    (proposal,) = classify_candidates(
        lesson_document(candidate),
        packet_for(identity, first_qualifications=(PARTIAL_VERIFICATION,)),
        (),
        Path("/project/MEMORY.md"),
        identity,
    )
    assert proposal.markdown == "- Keep backups."


def packet_for(identity, rounds=1, text=None, first_qualifications=()):
    evidence = tuple(
        evidence_receipt(
            text or f"Review {index}: observed one successful run."
        ).model_copy(
            update={
                "evidence_id": f"e-{index}",
                "qualifications": first_qualifications if index == 0 else (),
            }
        )
        for index in range(rounds)
    )
    return PacketContents(
        parent_run_id="run",
        parent_run_key="run",
        workflow_signature=identity.workflow_signature,
        parent_outcome="succeeded",
        qualifications=(),
        evidence=evidence,
        captured_at=evidence[0].captured_at,
        nodes=(),
    ).seal()


def checked_packet(identity, answer, observations):
    from crewplane.architecture.contracts.checks import CheckObservation

    packet = packet_for(identity, text=answer)
    evidence = list(packet.evidence)
    for index, (observation, coordinates) in enumerate(observations, 1):
        check = CheckObservation(
            **{
                "targets": ("test_policy",),
                "result": "passed",
                "passed": 1,
                "failed": 0,
                "skipped": 0,
                "ordinal": index,
                **observation,
            }
        )
        evidence.append(
            evidence_receipt(check.model_dump_json()).model_copy(
                update={
                    "kind": "captured_check",
                    "evidence_id": f"hidden-{index}",
                    "quote_spans": (),
                    "attempt": check.attempt,
                    **coordinates,
                }
            )
        )
    return packet.model_copy(update={"evidence": tuple(evidence)})


@pytest.mark.parametrize(
    ("changes", "coordinates", "supported"),
    [
        ({}, {}, True),
        ({"incomplete": True}, {}, False),
        ({"passed": 2}, {}, False),
        ({"skipped": 1}, {}, False),
        ({"targets": ()}, {}, False),
        ({"targets": ("test_other",)}, {}, False),
        ({"targets": ("test_policy", "test_other")}, {}, False),
        ({"attempt": 2}, {}, False),
        ({}, {"node_id": "other"}, False),
        ({}, {"task_id": "beta"}, False),
        ({}, {"round_num": 2}, False),
        ({}, {"audit_round_num": 2}, False),
    ],
)
def test_fix_without_result_quote_requires_exact_independent_support(
    identity, changes, coordinates, supported
):
    packet = checked_packet(
        identity,
        "Corrected the offset error. Ran test_policy.",
        [(changes, coordinates)],
    )
    fix = compatible_lesson(
        title="Offsets",
        body="Apply edits in reverse to preserve offsets.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=({"answer_id": "e-0", "target": "test_policy"},),
    )
    (result,) = classify_candidates(
        lesson_document(fix), packet, (), Path("/project/MEMORY.md"), identity
    )
    assert result.disposition == ("pending" if supported else "unsaved")
    assert "hidden-1" not in packet.answer_input()
    with pytest.raises(ValueError, match="work evidence"):
        classify_candidates(
            lesson_document(fix.model_copy(update={"evidence_ids": ("hidden-1",)})),
            packet,
            (),
            Path("/project/MEMORY.md"),
            identity,
        )


@pytest.mark.parametrize(
    "case", ["no-check", "omitted-target", "invented", "failed-recheck", "later-review"]
)
def test_unverified_fix_does_not_block_an_independent_decision(identity, case):
    observations = [] if case == "no-check" else [({}, {})]
    if case in {"failed-recheck", "later-review"}:
        observations.append(
            (
                {"result": "failed", "passed": 0, "failed": 1},
                {"role": "reviewer"} if case == "later-review" else {},
            )
        )
    packet = checked_packet(
        identity,
        "Retried test_policy_other" if case == "invented" else "test_policy passed",
        observations,
    )
    fix = compatible_lesson(
        title="Policy",
        body="Validate missing steps.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=()
        if case == "omitted-target"
        else ({"answer_id": "e-0", "target": "test_policy"},),
    )
    decision = compatible_lesson(
        title="Staging", body="Keep backups.", evidence_ids=("e-0",)
    )
    rejected, accepted = classify_candidates(
        lesson_document(fix, decision), packet, (), Path("/project/MEMORY.md"), identity
    )
    assert rejected.disposition == "unsaved"
    assert accepted.disposition == "pending"


def test_semantic_guidance_needs_no_test_or_test_reference(identity):
    result = "Both the transcript and the speaker index now use the corrected title."
    packet = packet_for(
        identity, text=f"Editors adopted the dual correction rule. {result}"
    )
    decision = compatible_lesson(
        title="Titles",
        body="Correct both records when a speaker changes their title.",
        evidence_ids=("e-0",),
    )
    correction = compatible_lesson(
        title="Index",
        body="Refresh the speaker index after correcting the transcript.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=({"answer_id": "e-0", "result_quote": result},),
    )
    adopted, fixed = classify_candidates(
        lesson_document(decision, correction), packet, (), Path("MEMORY.md"), identity
    )
    assert adopted.disposition == fixed.disposition == "pending"
    assert adopted.verification is None
    assert fixed.verification == "agent_reported"
    assert result not in fixed.markdown


INITIAL_REVIEW = {"round_num": 0, "role": "reviewer", "task_id": "alpha_reviewer_0"}


@pytest.mark.parametrize(
    ("observations", "incomplete", "expected"),
    [
        ([], False, "agent_reported"),
        ([({"passed": 3}, {})], False, "agent_reported"),
        (
            [({"incomplete": True, "targets": (), "passed": 21}, {})],
            True,
            "agent_reported",
        ),
        ([({}, {})], True, "agent_reported"),
        ([({}, {})], False, "independent"),
        ([({"result": "failed", "failed": 1}, {})], True, None),
        ([({"skipped": 1}, {})], False, None),
        ([({"targets": (), "result": "failed", "failed": 2}, {})], True, None),
        (
            [({"target_sha256": "a" * 64}, {}), ({"target_sha256": "b" * 64}, {})],
            False,
            None,
        ),
        (
            [({}, {}), ({"result": "failed", "failed": 1}, {"role": "reviewer"})],
            True,
            None,
        ),
        ([({"result": "failed", "failed": 1}, {}), ({}, {})], False, "independent"),
        (
            [({"result": "failed", "passed": 0, "failed": 1}, INITIAL_REVIEW)],
            False,
            None,
        ),
        (
            [
                ({"skipped": 1}, INITIAL_REVIEW),
                ({}, {**INITIAL_REVIEW, "task_id": "beta_reviewer_0"}),
            ],
            False,
            None,
        ),
        ([({"skipped": 1}, INITIAL_REVIEW), ({"passed": 2}, {})], False, None),
        (
            [({"result": "failed", "failed": 1}, INITIAL_REVIEW), ({}, {})],
            False,
            "independent",
        ),
        (
            [({"skipped": 1}, INITIAL_REVIEW), ({}, INITIAL_REVIEW)],
            False,
            "agent_reported",
        ),
    ],
)
def test_cited_result_only_supplements_missing_positive_evidence(
    identity, observations, incomplete, expected
):
    result = "The corrected rule preserved the original cancellation."
    packet = checked_packet(identity, f"Ran test_policy. {result}", observations)
    answer, *checks = packet.evidence
    answer = answer.model_copy(update={"check_capture_incomplete": incomplete})
    packet = packet.model_copy(update={"evidence": (answer, *checks)})
    fix = compatible_lesson(
        title="Cancellation",
        body="Keep the original cancellation during summary printing.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=(
            {"answer_id": "e-0", "target": "test_policy", "result_quote": result},
        ),
    )
    (proposal,) = classify_candidates(
        lesson_document(fix), packet, (), Path("MEMORY.md"), identity
    )
    assert proposal.disposition == ("pending" if expected else "unsaved")
    assert proposal.verification == expected


@pytest.mark.parametrize(
    ("target", "quote"),
    [
        ("test_invented", "The result matched."),
        ("test_policy", "The invented result matched."),
        ("test_policy", "The result passed."),
        ("test_policy", " "),
        (None, "The invented result matched."),
    ],
)
def test_result_must_come_from_the_cited_answer(identity, target, quote):
    packet = packet_for(
        identity, text="Ran test_policy. The result matched. It passed."
    )
    check = {"answer_id": "e-0", "result_quote": quote}
    if target:
        check["target"] = target
    fix = compatible_lesson(
        title="Policy",
        body="Keep the existing policy.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=(check,),
    )
    (proposal,) = classify_candidates(
        lesson_document(fix), packet, (), Path("MEMORY.md"), identity
    )
    assert proposal.disposition == "unsaved"


def test_reported_result_cannot_authorize_a_conditional_decision_or_replacement(
    identity,
):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    approval = "Adopt two backups if test_policy passes."
    packet = packet_for(identity, text=f"{approval} Both backups passed.")
    check = {
        "answer_id": "e-0",
        "target": "test_policy",
        "result_quote": "Both backups passed.",
    }
    decision = compatible_lesson(
        title="Backups",
        body="Keep two backups.",
        evidence_ids=("e-0",),
        required_checks=(check,),
    )
    replacement = decision.model_copy(
        update={
            "basis": "demonstrated_fix",
            "comparison": LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id="e-0",
                authority_quote=approval,
            ),
        }
    )
    addition = decision.model_copy(update={"basis": "demonstrated_fix"})
    for candidates in ((decision,), (replacement, addition), (addition, replacement)):
        proposed = classify_candidates(
            lesson_document(*candidates),
            packet,
            (section,),
            Path("MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        assert all(p.disposition != "pending" for p in proposed)


QUALIFIED = "tests/test_backups.py::test_policy"
DAILY = "tests/test_backups.py::TestDaily::test_policy"
WEEKLY = "tests/test_backups.py::TestWeekly::test_policy"


@pytest.mark.parametrize(
    ("reference", "commands", "supported"),
    [
        (QUALIFIED, [(QUALIFIED, True)], True),
        (DAILY, [("./tests//test_backups.py::TestDaily::test_policy", True)], True),
        (DAILY, [(WEEKLY, True)], False),
        (QUALIFIED, [("other/test_backups.py::test_policy", True)], False),
        ("test_policy", [(DAILY, True), (WEEKLY, True)], False),
        ("test_policy", [(DAILY, None), (WEEKLY, True)], False),
        (DAILY, [(DAILY, True), (WEEKLY, False)], True),
        (DAILY, [(DAILY, True), (DAILY, False)], False),
        ("test_policy", [(QUALIFIED, False), (QUALIFIED, True)], True),
        ("test_policy", [(QUALIFIED, True), (QUALIFIED, None)], False),
        ("test_policy", [(f"{DAILY} {WEEKLY}", True)], False),
        ("test_policy", [(f"{DAILY} -k policy", True)], False),
        ("test_policy", [(f"{DAILY}[linux]", True)], False),
        ("test_policy", [(f"../{DAILY}", True)], False),
        ("test_policy", [("tests/test_backups.py", False), (QUALIFIED, True)], True),
    ],
)
def test_check_must_match_the_cited_reference(identity, reference, commands, supported):
    packet = checked_packet(identity, f"Ran {reference}.", codex_observations(commands))
    assert_policy_verification(identity, packet, supported, target=reference)


@pytest.mark.parametrize(
    ("target", "recheck", "passed", "expected"),
    [
        (f"{DAILY}[linux]", DAILY, False, None),
        (f"{DAILY}[linux]", DAILY, None, None),
        ("test_policy[linux]", DAILY, False, None),
        ("test_policy[linux::x86]", DAILY, False, None),
        (f"{DAILY}[linux]", DAILY, True, "agent_reported"),
        (f"{DAILY}[linux]", WEEKLY, False, "agent_reported"),
        (f"/project/{DAILY}", DAILY, False, None),
        (f"/project/{DAILY}", DAILY, None, None),
        (f"/project/{DAILY}[linux]", DAILY, False, None),
        (f"/project/{DAILY}", DAILY, True, "agent_reported"),
        (f"/project/{DAILY}", WEEKLY, False, "agent_reported"),
        ("TestDaily::test_policy", DAILY, False, None),
        ("TestDaily::test_policy[linux]", DAILY, None, None),
        (f"/snapshot/{DAILY}", DAILY, False, None),
        (f"/snapshot[1]/{DAILY}", DAILY, False, None),
        (f"/snapshot/{DAILY}", DAILY, None, None),
        (f"/snapshot/{DAILY}", "test_jobs.py::test_other", False, "agent_reported"),
    ],
)
def test_reported_result_respects_rechecks(identity, target, recheck, passed, expected):
    selector = DAILY + target.partition("test_policy")[2]
    observations = codex_observations([(selector, True), (recheck, passed)])
    assert_reported_result(identity, target, observations, expected)


@pytest.mark.parametrize(
    ("target", "recheck", "reviewer", "expected"),
    [
        ("tests/test_backups.py", False, False, None),
        ("tests/test_backups.py", None, True, None),
        ("tests/test_backups.py::TestDaily", False, True, None),
        ("tests/test_backups.py", True, False, "agent_reported"),
        (f"tests/../{DAILY}", False, False, None),
        (f"/project/tests/../{DAILY}", None, True, None),
    ],
)
def test_unfocused_citation_respects_focused_rechecks(
    identity, target, recheck, reviewer, expected
):
    observations = codex_observations([(target, True), (DAILY, recheck)], reviewer)
    assert_reported_result(identity, target, observations, expected)


@pytest.mark.parametrize(
    ("review", "current", "expected"),
    [
        ([(DAILY, False), (WEEKLY, True)], "tests/test_backups.py", None),
        ([(DAILY, None), (WEEKLY, True)], "tests/test_backups.py", None),
        ([(DAILY, False)], WEEKLY, None),
        ([(DAILY, False)], DAILY, "independent"),
        (
            [(DAILY, False), (WEEKLY, True), (DAILY, True)],
            "tests/test_backups.py",
            "agent_reported",
        ),
    ],
)
def test_prior_failure_requires_a_focused_pass_of_the_same_test(
    identity, review, current, expected
):
    observations = [(check, INITIAL_REVIEW) for check, _ in codex_observations(review)]
    observations.extend(codex_observations([(current, True)]))
    assert_reported_result(identity, "test_policy", observations, expected)


@pytest.mark.parametrize("failed", [DAILY, "tests/test_backups.py::TestDaily"])
@pytest.mark.parametrize(
    ("recheck", "expected"), [(DAILY, "agent_reported"), (WEEKLY, None)]
)
def test_later_review_resolves_only_the_matching_failure(
    identity: LearningIdentity, failed: str, recheck: str, expected: str | None
) -> None:
    failure, _ = codex_observations([(failed, False)])[0]
    checks = codex_observations(
        [("tests/test_backups.py", True), (recheck, True)], reviewer=True
    )
    assert_reported_result(
        identity, DAILY, [(failure, INITIAL_REVIEW), *checks], expected
    )


@pytest.mark.parametrize("result", [False, None], ids=["failure", "skip"])
@pytest.mark.parametrize(
    ("initial", "recheck", "expected"),
    [
        (DAILY, DAILY, "independent"),
        (DAILY, WEEKLY, None),
        (DAILY, "other/test_backups.py::TestDaily::test_policy", None),
        (f"{DAILY} -k policy", WEEKLY, None),
    ],
)
def test_only_the_cited_test_can_clear_an_aggregate_failure_or_skip(
    identity: LearningIdentity,
    result: bool | None,
    initial: str,
    recheck: str,
    expected: str | None,
) -> None:
    observations = codex_observations(
        [(initial, True), ("tests/test_backups.py::TestDaily", result)]
    )
    review, _ = codex_observations([(recheck, True)])[0]
    observations.append((review, {"role": "reviewer", "task_id": "alpha_reviewer_0"}))

    assert_reported_result(identity, "test_policy", observations, expected)
    assert_replacement_approval(
        identity,
        "Approve two backups if test_policy passes.",
        observations,
        True,
        expected is not None,
    )


def test_earlier_review_cannot_clear_an_aggregate_with_a_different_test(
    identity: LearningIdentity,
) -> None:
    review = codex_observations(
        [("tests/test_backups.py::TestDaily", False), (WEEKLY, True)]
    )
    observations = [(check, INITIAL_REVIEW) for check, _ in review]
    daily, coordinates = codex_observations([(DAILY, True)])[0]
    observations.append(({**daily, "passed": 2}, coordinates))

    assert_reported_result(identity, "test_policy", observations, None)


def assert_reported_result(identity, target, observations, expected):
    result = "The daily backup preserved file permissions."
    packet = checked_packet(identity, f"Ran {target}. {result}", observations)
    fix = compatible_lesson(
        title="Backups",
        body="Preserve file permissions in daily backups.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=(
            {"answer_id": "e-0", "target": target, "result_quote": result},
        ),
    )
    (proposal,) = classify_candidates(
        lesson_document(fix),
        packet,
        (),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
        project_root=Path("/project"),
    )
    assert proposal.disposition == ("pending" if expected else "unsaved")
    assert proposal.verification == expected


def test_check_accepts_a_colon_before_the_reported_result(identity):
    packet = checked_packet(
        identity, f"{DAILY}: passed.", codex_observations([(DAILY, True)])
    )
    assert_policy_verification(identity, packet, True, target=DAILY)


@pytest.mark.parametrize(
    "mention",
    [
        DAILY,
        f"{DAILY}[linux]",
        "test_policy_extra",
        "test_policy::test_other",
        "test_policy.py",
        "test_policy[linux]",
    ],
)
def test_cannot_shorten_a_cited_reference_to_a_bare_name(identity, mention):
    packet = checked_packet(
        identity, f"Ran {mention}.", codex_observations([(WEEKLY, True)])
    )
    assert_policy_verification(identity, packet, False)


@pytest.mark.parametrize(
    "scope",
    [
        "tests/",
        "tests/test_backups.py",
        f"../{DAILY}",
        f"{DAILY}[linux]",
        f"{DAILY} {WEEKLY}",
        f"{DAILY} -k policy",
    ],
)
@pytest.mark.parametrize("result", [False, None])
@pytest.mark.parametrize("reviewer", [False, True])
def test_uncertain_recheck_precludes_saving(identity, scope, result, reviewer):
    observations = codex_observations([(DAILY, True), (scope, result)], reviewer)
    packet = checked_packet(identity, f"Ran {DAILY}.", observations)
    assert_policy_verification(identity, packet, False, target=DAILY)


def codex_observations(commands, reviewer=False):
    from crewplane.adapters.invokers.cli_invoker.providers.codex_checks import (
        capture_checks,
    )
    from crewplane.architecture.contracts import CommandResult

    outcomes = {True: "passed", False: "failed", None: "skipped"}
    events = [
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": f"pytest {selector}",
                    "aggregated_output": f"1 {outcomes[passed]} in 0.1s",
                    "exit_code": int(passed is False),
                    "status": "failed" if passed is False else "completed",
                },
            }
        )
        for selector, passed in commands
    ]
    capture = capture_checks(CommandResult(0, "\n".join(events), ""))
    assert len(capture.observations) == len(commands)
    assert "private_marker" not in capture.model_dump_json()
    assert "private-repo" not in capture.model_dump_json()
    return [
        (item.model_dump(), {"role": "reviewer"} if reviewer and index else {})
        for index, item in enumerate(capture.observations)
    ]


def assert_policy_verification(identity, packet, supported, target="test_policy"):
    fix = compatible_lesson(
        title="Policy",
        body="Validate missing steps.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=({"answer_id": "e-0", "target": target},),
    )
    (result,) = classify_candidates(
        lesson_document(fix), packet, (), Path("/project/MEMORY.md"), identity
    )
    assert result.disposition == ("pending" if supported else "unsaved")


@pytest.mark.parametrize("peer_first", [True, False])
@pytest.mark.parametrize("later_round", [True, False])
@pytest.mark.parametrize("overflow", [True, False])
def test_failed_peer_requires_a_sequenced_recheck(
    identity, peer_first, later_round, overflow
):
    failed = {"result": "failed", "passed": 0, "failed": 1}
    if overflow:
        failed.update(
            targets=tuple(f"test_{i}" for i in range(8)),
            incomplete=True,
            failed=9,
        )
    failure = (failed, {"task_id": "beta"})
    observations = [failure, ({}, {})]
    if not peer_first:
        observations.reverse()
    packet = checked_packet(identity, "test_policy passed", observations)
    if later_round:
        packet = packet.model_copy(
            update={
                "evidence": tuple(
                    item.model_copy(update={"round_num": 2})
                    if item.task_id != "beta"
                    else item
                    for item in packet.evidence
                )
            }
        )
    fix = compatible_lesson(
        title="Policy",
        body="Validate missing steps.",
        basis="demonstrated_fix",
        evidence_ids=("e-0",),
        required_checks=({"answer_id": "e-0", "target": "test_policy"},),
    )
    (result,) = classify_candidates(
        lesson_document(fix), packet, (), Path("/project/MEMORY.md"), identity
    )
    assert result.disposition == ("pending" if later_round else "unsaved")


@pytest.mark.parametrize(
    ("commands", "supported"),
    [
        ([], False),
        ([(QUALIFIED, False)], False),
        ([(QUALIFIED, None)], False),
        ([("tests/test_exports.py::test_other", True)], False),
        ([(QUALIFIED, True)], True),
        ([(QUALIFIED, True), (QUALIFIED, False)], False),
        ([(QUALIFIED, False), (QUALIFIED, True)], True),
    ],
)
def test_conditional_approval_keeps_matching_additions_blocked(
    identity, commands, supported
):
    quote = "Adopt two backups if test_policy passes."
    assert_replacement_approval(
        identity,
        quote,
        codex_observations(commands) if commands else [],
        True,
        supported,
    )


def test_unconditional_approval_with_build_assignment(identity):
    quote = (
        "We approved two backups and the race-test command make test TEST_PROFILE=race."
    )
    assert_replacement_approval(identity, quote, [], False, True)


def assert_replacement_approval(identity, quote, observations, required, supported):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    packet = checked_packet(identity, "x" * 5000 + quote, observations)
    addition = compatible_lesson(
        title="Backups", body="Keep two backups.", evidence_ids=("e-0",)
    )
    replacement = compatible_lesson(
        title=addition.title,
        body=addition.body,
        evidence_ids=addition.evidence_ids,
        required_checks=({"answer_id": "e-0", "target": "test_policy"},)
        if required
        else (),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id="e-0",
            authority_quote=quote,
        ),
    )
    for pair in permutations((replacement, addition)):
        proposals = classify_candidates(
            lesson_document(*pair),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        assert [p.operation for p in proposals if p.disposition == "pending"] == (
            ["update"] if supported else []
        )


@pytest.mark.parametrize(
    "scope",
    [
        "tests/test_backups.py -k TEST_BACKUPS",
        "tests/test_backups.py -k 'policy or test_restore'",
        "tests/test_backups.py::BackupTests",
    ],
)
@pytest.mark.parametrize("result", [False, None])
def test_uncertain_negative_recheck_blocks_focused_pass(identity, scope, result):
    first = "tests/test_backups.py::BackupTests::test_policy"
    observations = codex_observations([(first, True), (scope, result)])
    packet = checked_packet(identity, "Ran test_policy.", observations)
    assert_policy_verification(identity, packet, False)
    assert_replacement_approval(
        identity,
        "Approve two backups if test_policy passes.",
        observations,
        True,
        False,
    )


def test_retiring_test_as_release_gate_is_an_unconditional_decision(identity):
    assert_replacement_approval(
        identity,
        "Approved two backups and retiring test_legacy as a release gate.",
        [],
        False,
        True,
    )


def test_rejected_replacement_still_disputes_a_different_rule(identity):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    rules = ("Keep two backups.", "Keep three backups.")
    decisions = [replacement_decision(section.markdown, rule) for rule in rules]
    packet = packet_for(identity, text="\n".join(decisions))
    proposals = [
        compatible_lesson(
            title="Backups",
            body=body,
            evidence_ids=("e-0",),
            comparison=LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id="e-0",
                authority_quote=decision,
            ),
        )
        for body, decision in zip(
            (rules[0], f"{rules[1]} {PARTIAL_VERIFICATION}"), decisions, strict=True
        )
    ]
    for order in permutations(proposals):
        classified = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        assert all(p.disposition == "unsaved" for p in classified)
        assert {p.reason for p in classified} == {
            "execution_warning_in_guidance",
            "overlapping_replacement_targets",
        }


@pytest.mark.parametrize("same_target", [True, False])
@pytest.mark.parametrize(
    "suffix, addition_suffix, equivalent",
    [
        ("", "", True),
        (" [policy](checks.md#ops+checks)", " [policy](checks.md#ops%2Bchecks)", True),
        (
            " [policy](checks.md?q=a+b#ops+checks)",
            " [policy](checks.md?q=a%2Bb#ops%2Bchecks)",
            False,
        ),
        pytest.param(
            " [policy](checks.md#rollback)",
            " [policy](../MEMORY/CHECKS.md#rollback)",
            True,
            marks=requires_project_memory,
        ),
        *(
            pytest.param(
                " [policy](checks.md#rollback)",
                " [policy](../memory/CHECKS.md#rollback)",
                alias,
                id="topic-alias" if alias else "distinct-topics",
                marks=requires_project_memory,
            )
            for alias in (True, False)
        ),
        (
            " [policy](checks.md#rollback)",
            " [policy](../memory/checks.md#rollback)",
            True,
        ),
        (
            " [policy](../memory/checks.md#rollback)",
            " [policy](checks.md#rollback)",
            True,
        ),
        (
            " [policy](checks.md#rollback)",
            " [policy](../outside/checks.md#rollback)",
            False,
        ),
    ],
)
def test_explicit_conflict_blocks_replacement_and_equivalent_addition_in_any_order(
    tmp_path, monkeypatch, identity, same_target, suffix, addition_suffix, equivalent
):
    target = Path("/project/.crewplane/memory/MEMORY.md")
    resolve_alias = None
    if "CHECKS.md" in addition_suffix:
        from crewplane.artifacts.memory.snapshot import capture_snapshot

        target = initialize_memory(tmp_path)
        write_topic_case_variants(
            target.with_name("checks.md"), monkeypatch, equivalent
        )
        if "/MEMORY/" in addition_suffix:
            write_memory_directory_variant(target.parent, monkeypatch, True)
        resolve_alias = capture_snapshot(tmp_path).link_target_uri
    (section,) = section_markdown("MEMORY.md", b"- Run one staging check.\n")
    (other,) = section_markdown("checks.md", b"- Run three staging checks.\n")
    disputed = section if same_target else other
    advice = f"Run two staging checks{suffix}."
    decision = replacement_decision(section.markdown, advice)
    packet = packet_for(identity, text=decision)
    addition = compatible_lesson(
        title="Staging",
        body=f"Run **two** staging checks{addition_suffix}.",
        evidence_ids=("e-0",),
    )
    update = addition.model_copy(
        update={
            "body": advice,
            "comparison": LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id="e-0",
                authority_quote=decision,
            ),
        }
    )
    conflict = update.model_copy(
        update={
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(disputed.identity,),
                explanation="The review requirements disagree.",
                missing_decision="Confirm which check count is approved.",
            ),
        }
    )
    independent = compatible_lesson(
        title="Logging", body="Preserve release logs.", evidence_ids=("e-0",)
    )

    for ordering in permutations((update, conflict, addition)):
        batch = classify_candidates(
            lesson_document(*ordering, independent),
            packet,
            (section, other),
            target,
            identity,
            resolve_alias=resolve_alias,
            supplied_section_ids=frozenset({section.identity, other.identity}),
        )
        decisions = {p.comparison.decision: p for p in batch[:-1]}
        primary = decisions["conflict"]
        assert primary.disposition == "unsaved"
        assert primary.conflicting_sections[0].section_id == disputed.identity
        if same_target:
            assert decisions["replace"].duplicate_of == primary.proposal_id
        else:
            assert decisions["replace"].disposition == "unsaved"
            assert decisions["replace"].reason == "conflicting_replacement"
        if equivalent:
            assert decisions["compatible"].duplicate_of == primary.proposal_id
        else:
            assert decisions["compatible"].disposition == "pending"
        assert batch[-1].disposition == "pending"


@pytest.mark.parametrize("provided", [False, True], ids=["generated", "provided"])
@pytest.mark.parametrize(
    ("decision", "partial_update"),
    [
        ("conflict", False),
        ("compatible", False),
        ("replace", True),
        ("replace", False),
        ("equivalent", False),
    ],
)
def test_group_advice_and_report_partial_failure_separately(
    identity, decision, partial_update, provided
):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    body = (
        "Retain a single backup." if decision == "equivalent" else "Keep two backups."
    )
    quote = replacement_decision(section.markdown, body)
    packet = packet_for(
        identity, rounds=2, text=quote, first_qualifications=(PARTIAL_VERIFICATION,)
    )
    primary_source, other_source = packet.evidence
    if decision == "replace" and not partial_update:
        primary_source, other_source = other_source, primary_source
    addition = compatible_lesson(
        title="Staging", body=body, evidence_ids=(other_source.evidence_id,)
    )
    comparison = LessonComparison(
        decision=decision,
        section_ids=() if decision == "compatible" else (section.identity,),
        authority_evidence_id=primary_source.evidence_id
        if decision == "replace"
        else None,
        authority_quote=quote if decision == "replace" else "",
        explanation="Conflicting staging requirements."
        if decision == "conflict"
        else "",
        missing_decision="Decide how many backups." if decision == "conflict" else "",
    )
    other = addition.model_copy(
        update={"comparison": comparison, "evidence_ids": (primary_source.evidence_id,)}
    )
    if provided:
        warning = PARTIAL_VERIFICATION.replace(" invocation", "\ninvocation")
        qualified = {"body": f"{body} {warning}"}
        if other.evidence_ids == ("e-0",):
            other = other.model_copy(update=qualified)
        else:
            addition = addition.model_copy(update=qualified)
    for order in permutations((other, addition)):
        batch = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        if decision == "equivalent":
            assert all(p.reason == "already_present" for p in batch)
            assert all(
                p.equivalent_section_digest == digest_payload(section.content)
                for p in batch
            )
            assert all(p.duplicate_of is None for p in batch)
            continue
        primary, duplicate = sorted(batch, key=lambda p: p.duplicate_of is not None)
        assert PARTIAL_VERIFICATION in primary.qualifications
        assert duplicate.duplicate_of == primary.proposal_id
        blocked = decision == "conflict" or (
            decision == "replace" and provided and partial_update
        )
        assert primary.disposition == ("unsaved" if blocked else "pending")
        if not blocked:
            assert primary.markdown == "- " + body
        assert primary.comparison == comparison
        assert {p.evidence[0].evidence_id for p in batch} == {"e-0", "e-1"}
        if decision != "compatible":
            assert primary.evidence == (primary_source.binding(),)
            assert duplicate.evidence == (other_source.binding(),)


@pytest.mark.parametrize("partial", [False, True])
def test_echoed_warning_cannot_bypass_conflict(identity, partial):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    packet = packet_for(
        identity,
        rounds=2,
        first_qualifications=(PARTIAL_VERIFICATION,) if partial else (),
    )
    body = "Keep two backups."
    conflict = compatible_lesson(
        title="Staging", body=body, evidence_ids=("e-0",)
    ).model_copy(
        update={
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(section.identity,),
                explanation="The backup counts differ.",
                missing_decision="Choose the count.",
            )
        }
    )
    addition = compatible_lesson(
        title="Staging", body=f"{body}\n{PARTIAL_VERIFICATION}", evidence_ids=("e-1",)
    )
    for order in permutations((addition, conflict)):
        batch = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        primary = next(p for p in batch if p.comparison.decision == "conflict")
        other = next(p for p in batch if p.comparison.decision == "compatible")
        assert primary.disposition == "unsaved"
        assert other.markdown.count(PARTIAL_VERIFICATION) == 1
        assert other.duplicate_of == primary.proposal_id
        assert (PARTIAL_VERIFICATION in primary.qualifications) == partial


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_blank_lines_cannot_separate_a_conflict_from_its_advice(identity, newline):
    packet = packet_for(identity)
    (section,) = section_markdown("MEMORY.md", b"- Run one check.")
    body = "Run two checks.  \nUse `a  b`.  "
    addition = compatible_lesson(title="Checks", body=body, evidence_ids=("e-0",))
    conflict = addition.model_copy(
        update={
            "body": f"  \n\t\n{body}\n  \n\t".replace("\n", newline),
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(section.identity,),
                explanation="Check counts differ.",
                missing_decision="Confirm the required count.",
            ),
        }
    )
    for order in permutations((addition, conflict)):
        batch = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
        )
        blocked = next(p for p in batch if p.comparison.decision == "conflict")
        repeat = next(p for p in batch if p.comparison.decision == "compatible")
        assert blocked.markdown == "- Run two checks.  \n  Use `a  b`.  "
        assert repeat.duplicate_of == blocked.proposal_id
        assert not any(p.disposition == "pending" for p in batch)


def test_unclassifiable_proposal_is_unsaved_independently(identity):
    incomplete = compatible_lesson(
        title="Checks", body="Run Check 1 below.", evidence_ids=("e-0",)
    )
    independent = compatible_lesson(
        title="Logs", body="Keep logs.", evidence_ids=("e-0",)
    )
    blocked, pending = classify_candidates(
        lesson_document(incomplete, independent),
        packet_for(identity),
        (),
        Path("/project/MEMORY.md"),
        identity,
    )
    assert (blocked.disposition, blocked.reason) == (
        "unsaved",
        "unsafe_markdown_append",
    )
    assert pending.disposition == "pending"


@pytest.mark.parametrize(
    "text", ["- Run Check 1 below.", "- Run:\n\n  ~~~sh\n  verify"]
)
def test_incomplete_proposal_cannot_confirm_existing_advice(text):
    matcher = LessonMatcher(section_markdown("MEMORY.md", text.encode()))
    assert matcher.proposal_key("MEMORY.md", text) is None
    assert not matcher.find_matching_advice("MEMORY.md", text)


@pytest.mark.parametrize(
    "left,right,same",
    [
        (
            "Read [guide](https://example.org/guide)",
            "Read [guide](HTTPS://Example.org:443/ops/../guide)",
            True,
        ),
        ("Read [guide](/guide)", "Read [guide](/ops/../guide)", True),
        (
            "Read [guide](http://example.org/)",
            "Read [guide](http://EXAMPLE.ORG:80)",
            True,
        ),
        (
            "Read [guide](//example.org/guide)",
            "Read [guide](//EXAMPLE.org/ops/../guide)",
            True,
        ),
        ("Read [guide](//example.org/)", "Read [guide](//example.org:443/)", False),
        ("Read [guide](//example.org/)", "Read [guide](https://example.org/)", False),
        ("Read [guide](//a/Guide?q=1#x)", "Read [guide](//a/guide?q=1#x)", False),
        ("Read [guide](/guide?a=1)", "Read [guide](/guide?a=2)", False),
        ("Read [guide](/guide#one)", "Read [guide](/guide#two)", False),
        ("Read [guide](/guide?)", "Read [guide](/guide)", False),
        ("Read [guide](/guide/)", "Read [guide](/guide)", False),
        ("Read [guide](/ops//guide)", "Read [guide](/ops/guide)", False),
        ("Read [guide](/ops%2Fguide)", "Read [guide](/ops/guide)", False),
        ("Read [guide](/Guide)", "Read [guide](/guide)", False),
        ("Run:\n\n  ~~~sh\n  echo 1\n  ~~~", "Run:\n\n  ~~~ sh\n  echo 1\n  ~~~", True),
        ("Run:\n\n  ~~~sh\n  echo 1\n  ~~~", "Run:\n\n  ~~~py\n  echo 1\n  ~~~", False),
        ("Run:\n\n  ~~~\n  echo 1\n  ~~~", "Run:\n\n      echo 2", False),
        ("Keep **two** backups.", "Keep two backups.", True),
        ("Run `verify_new`.", "Run <code>verify_new</code>.", True),
        ("Run <CODE>check  all</CODE>.", "Run `check  all`.", True),
        ("Run `check all`.", "Run <code>check  all</code>.", False),
        ("Run `check all`.", "Run <code>check&nbsp;all</code>.", False),
        (
            'Run <code class="sh">check all</code>.',
            'Run <code class="sh">check\u00a0all</code>.',
            False,
        ),
        (
            "Run <code>check **all**</code>.",
            "Run <code>check&nbsp;**all**</code>.",
            False,
        ),
        ("Run `check all`.", "Run `check\u00a0all`.", False),
        (
            "Run:\n\n  ~~~\n  echo 1\n  ~~~",
            "Run:\n\n  ~~~\n  echo\u00a01\n  ~~~",
            False,
        ),
        ("Keep two backups.", "Keep two&nbsp;backups.", True),
        ("Keep two backups.", "&nbsp;Keep two backups.&#160;", True),
        ("Keep two backups.", "Keep two backups.\n\n  &nbsp;", True),
        ("Keep two backups.", "Keep two backups.\n  ###", False),
        ("Keep two backups.", "Keep two backups.\n\n  \u00a0", True),
        ("Run.\n  Log.", "Run.  \n  Log.", False),
        ("Run.  \n  Log.", "Run.<br>Log.", True),
        ("Run.  \n  Log.", "Run.<br/>Log.", True),
        ("Run.  \n  Log.", "Run. <br /> Log.", True),
        ("Run.  \n  Log.", 'Run.<br class="note">Log.', False),
        ("<code>Run.<br>Log.</code>", "<code>Run.<br/>Log.</code>", False),
        ("Run.  \n  Log.", "Run.&nbsp;  \n  &nbsp;Log.", True),
        ("Keep two backups.", "**Keep two backups.&#xA0;**", True),
        ("Run `check`", "Run&#160;`check`&nbsp;", True),
        ("Run `check`", "Run`check`", False),
        ("Run `check` now.", "Run `check`now.", False),
        ("See [docs](policy.md).", "See[docs](policy.md).", False),
        ("Run `check`", "Run <code>check&nbsp;</code>", False),
        ("Run `verify_new`.", "Run <code>verify_old</code>.", False),
        ("Run verify_new.", "Run <code>verify_new</code>.", False),
        ("Run `verify_new`.", 'Run <code class="old">verify_new</code>.', False),
        (
            "Backups:\n  <table><tr><td>A</td><td>B</td></tr></table>",
            "Backups:\n  <table>\n    <tr>\n    <td>A</td>  <td>B</td>\n    </tr>\n  </table>",
            True,
        ),
        (
            "Backups:\n  <table><tr><td><b>A</b> <b>B</b></td></tr></table>",
            "Backups:\n  <table><tr><td><b>A</b><b>B</b></td></tr></table>",
            False,
        ),
        (
            "Backups:\n  <table><caption><b>A</b> <b>B</b></caption></table>",
            "Backups:\n  <table><caption><b>A</b><b>B</b></caption></table>",
            False,
        ),
        (
            "Backups:\n  <div><p><b>A</b> <b>B</b></p></div>",
            "Backups:\n  <div><p><b>A</b><b>B</b></p></div>",
            False,
        ),
        (
            "Backups:\n  <ol><li>A</li><li>B</li></ol>",
            "Backups:\n  <ol>\n    <li>A</li>  <li>B</li>\n  </ol>",
            True,
        ),
        (
            "Backups:\n  <ul><li><b>A</b> <b>B</b></li></ul>",
            "Backups:\n  <ul><li><b>A</b><b>B</b></li></ul>",
            False,
        ),
        ("Keep two backups.", "Never keep two backups.", False),
        ("<div>Run<br>checks.</div>", "<div>Run checks.</div>", False),
        ("<div>Accept 1 000.</div>", "<div>Accept 1&nbsp;000.</div>", False),
        ("<div><pre>A  B</pre></div>", "<div><pre>A B</pre></div>", False),
        ("<textarea>A\n  B</textarea>", "<textarea>A B</textarea>", False),
        ("<div>See <code>A</code></div>", "<div>See<code>A</code></div>", False),
        ('<div class="old">A</div>', '<div class="new">A</div>', False),
        ("<div>&lt;b&gt;A&lt;/b&gt;</div>", "<div><b>A</b></div>", False),
        ("<div>A<!--v1--></div>", "<div>A<!--v2--></div>", False),
        (
            '<div><em lang="de">A</em> B</div>',
            '<div><em lang="de">A B</em></div>',
            False,
        ),
        ("Keep two backups.", f"Keep two backups.\n  {PARTIAL_VERIFICATION}", False),
    ],
)
def test_matcher_preserves_significant_advice(left, right, same):
    sections = section_markdown("MEMORY.md", f"- {left}".encode())
    matcher = LessonMatcher(sections)
    assert bool(matcher.find_matching_advice("MEMORY.md", f"- {right}")) is same


def test_inline_parts_resume_prose_after_adjacent_plain_and_complex_code():
    tokens = parse_markdown(
        "Run  <code>a  b</code><code>c<br>d</code> <br>  Then  finish."
    )[1].children

    assert inline_parts(tokens) == [
        "Run ",
        ("code_inline", "a  b", {}),
        "",
        ("html_inline", "<code>", {}),
        "",
        ("text", "c", {}),
        "",
        ("html_inline", "<br>", {}),
        "",
        ("text", "d", {}),
        "",
        ("html_inline", "</code>", {}),
        "\nThen finish.",
    ]


def test_inline_parts_resolve_image_children_before_adjacent_html_links():
    anchor = '<a href="a b" title="Guide">'
    tokens = parse_markdown(f"![[doc](guide.md)](map.png){anchor}go</a>")[1].children
    targets = []

    def resolve(target):
        targets.append(target)
        return f"resolved/{target}"

    assert inline_parts(tokens) == [
        "",
        ("image", "[doc](guide.md)", {"src": "map.png", "alt": ""}),
        "",
        ("html_inline", anchor, {}),
        "go",
        ("html_inline", "</a>", {}),
        "",
    ]
    label = [
        "",
        ("link_open", "", {"href": "resolved/guide.md"}),
        "doc",
        ("link_close", "", {}),
        "",
    ]
    assert inline_parts(tokens, resolve) == [
        "",
        ("image", label, {"src": "resolved/map.png", "alt": ""}),
        "",
        ("link_open", "", {"href": "resolved/a%20b", "title": "Guide"}),
        "go",
        ("link_close", "", {}),
        "",
    ]
    assert targets == ["map.png", "guide.md", "a%20b"]
    assert tokens[0].children[0].attrs["href"] == "resolved/guide.md"
    assert tokens[1].attrs == {}


def test_inline_parts_keep_resolved_image_when_child_resolution_fails():
    tokens = parse_markdown("![[doc](guide.md)](map.png)")[1].children
    image = tokens[0]

    def resolve(target):
        if target == "guide.md":
            raise ValueError(target)
        return f"resolved/{target}"

    with pytest.raises(ValueError, match="guide.md"):
        inline_parts(tokens, resolve)

    assert image.attrs["src"] == "resolved/map.png"
    assert image.children[0].attrs["href"] == "guide.md"


@pytest.mark.parametrize(
    "advice, reminder",
    [
        ("Keep two copies.", PARTIAL_VERIFICATION),
        ("<strong>Keep two copies.</strong>", f"<em>{PARTIAL_VERIFICATION}</em>"),
        (
            "<i>Keep A &amp; B.</i>",
            PARTIAL_VERIFICATION.replace(" this guidance", "&#32;this<br>guidance"),
        ),
    ],
)
def test_html_heading_reminder_preserves_the_rest_of_the_rule(advice, reminder):
    matcher = LessonMatcher(())

    def keys(heading):
        return matcher.proposal_keys(
            "MEMORY.md", f"- Backups:\n  1. <h3>{heading}</h3>"
        )

    clean = keys(advice)
    qualified = keys(f"{advice} {reminder}")
    assert clean.advice != qualified.advice
    assert clean.rule == qualified.rule
    assert clean.rule != keys(f"{advice} {reminder} Only on v2.").rule


@pytest.mark.parametrize(
    "clean, qualified",
    [
        (
            "<div>Keep copies.</div>",
            f"<div>{PARTIAL_VERIFICATION}<br>Keep copies.</div>",
        ),
        (
            "<div>Keep copies.</div>",
            f"<div>Keep copies.<br>{PARTIAL_VERIFICATION}</div>",
        ),
        ("<div>A<br>B</div>", f"<div>A<br>{PARTIAL_VERIFICATION}<br>B</div>"),
        ("Keep<br><br>copies.", f"Keep<br><br>copies. {PARTIAL_VERIFICATION}"),
    ],
)
def test_removing_reminder_preserves_unrelated_hard_breaks(clean, qualified):
    matcher = LessonMatcher(())
    plain = matcher.proposal_keys("MEMORY.md", f"- Backups:\n  {clean}")
    warned = matcher.proposal_keys("MEMORY.md", f"- Backups:\n  {qualified}")
    assert plain.advice != warned.advice
    assert plain.rule == warned.rule


@pytest.mark.parametrize(("advice", "qualified", "same_rule"), REMINDER_CASES)
@pytest.mark.parametrize("qualified_update", [False, True])
def test_reminder_keeps_scope_when_grouping_a_replacement(
    identity, advice, qualified, same_rule, qualified_update
):
    (section,) = section_markdown("MEMORY.md", b"- Use the old staging check.\n")
    with_reminder = f"{advice}\n{PARTIAL_VERIFICATION}"
    revised = with_reminder if qualified_update else advice
    decision = replacement_decision(section.markdown, revised)
    packet = packet_for(
        identity, rounds=2, text=decision, first_qualifications=(PARTIAL_VERIFICATION,)
    )
    update = LessonProposal(
        basis="adopted_decision",
        title="Staging checks",
        body=revised,
        evidence_ids=("e-1",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id="e-1",
            authority_quote=decision,
        ),
    )
    addition = compatible_lesson(title="Checks", body=qualified, evidence_ids=("e-0",))
    for order in permutations((update, addition)):
        batch = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        primary = next(p for p in batch if p.target)
        other = next(p for p in batch if not p.target)
        assert other.markdown == memory_bullet(qualified)
        assert primary.disposition == ("unsaved" if qualified_update else "pending")
        assert primary.markdown == memory_bullet(revised)
        if same_rule:
            assert other.duplicate_of == primary.proposal_id
            assert PARTIAL_VERIFICATION in primary.qualifications
        else:
            assert other.reason == "execution_warning_in_guidance"


@pytest.mark.parametrize("wrap", ["\n  ", "  \n  ", "\\\n  ", "<br>"])
def test_reflowed_reminder_only_blocks_writes(identity, wrap):
    advice = "- Run `verify` before publishing."
    qualified = f"{advice} {PARTIAL_VERIFICATION}"
    (original,) = section_markdown("MEMORY.md", advice.encode())
    packet = packet_for(identity, first_qualifications=(PARTIAL_VERIFICATION,))
    words = PARTIAL_VERIFICATION.split()
    for split in range(len(words)):
        first = " ".join([advice, *words[:split]])
        wrapped = first + wrap + " ".join(words[split:])
        candidate = compatible_lesson(
            title="Staging checks",
            body=wrapped.removeprefix("- ").replace("\n  ", "\n"),
            evidence_ids=("e-0",),
        )
        (proposal,) = classify_candidates(
            lesson_document(candidate), packet, (), Path("/project/ops.md"), identity
        )
        assert proposal.markdown == wrapped
        assert proposal.reason == "execution_warning_in_guidance"
        (copy,) = section_markdown("ops.md", proposal.markdown.encode())
        matcher = LessonMatcher((copy,))
        assert matcher.find_equivalent_copies(original) == (copy,)
        assert matcher.find_matching_advice("MEMORY.md", qualified) == (copy,)
        assert not matcher.find_matching_advice("MEMORY.md", advice)


@pytest.mark.parametrize("replace", [False, True])
def test_formatted_advice_groups_once_per_target(identity, replace):
    (section,) = section_markdown("MEMORY.md", b"- Keep one backup.\n")
    quote = replacement_decision(section.markdown, "Keep two backups.")
    packet = packet_for(identity, text=quote)
    plain = compatible_lesson(
        title="Staging", body="Keep two backups.", evidence_ids=("e-0",)
    )
    if replace:
        plain = plain.model_copy(
            update={
                "comparison": LessonComparison(
                    decision="replace",
                    section_ids=(section.identity,),
                    authority_evidence_id="e-0",
                    authority_quote=quote,
                )
            }
        )
    bold = plain.model_copy(update={"body": "Keep **two** backups."})
    for order in permutations((plain, bold)):
        primary, duplicate = classify_candidates(
            lesson_document(*order),
            packet,
            (section,),
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset({section.identity}),
        )
        assert primary.disposition == "pending"
        assert duplicate.duplicate_of == primary.proposal_id

    if not replace:
        existing = section_markdown("MEMORY.md", b"- Keep two backups.\n")
        (matched,) = classify_candidates(
            lesson_document(bold),
            packet,
            existing,
            Path("/project/MEMORY.md"),
            identity,
        )
        assert matched.reason == "already_present"


@pytest.mark.parametrize("overlap", [False, True])
def test_replacements_of_distinct_rules_cannot_publish_the_same_advice(
    identity, overlap
):
    sections = (
        *section_markdown("minimum.md", b"- Keep at least one backup.\n"),
        *section_markdown("maximum.md", b"- Keep at most three backups.\n"),
    )
    quote = "Replace both backup limits with exactly four backups."
    packet = packet_for(identity, text=quote)
    updates = [
        LessonProposal(
            basis="adopted_decision",
            title="Backups",
            body=body,
            evidence_ids=("e-0",),
            comparison=LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id="e-0",
                authority_quote=quote,
            ),
        )
        for section, body in zip(
            sections, ("Keep four backups.", "Keep **four** backups."), strict=True
        )
    ]
    matching = compatible_lesson(
        title="Backups", body="Keep four backups.", evidence_ids=("e-0",)
    )
    independent = compatible_lesson(
        title="Logging", body="Preserve release logs.", evidence_ids=("e-0",)
    )

    if overlap:
        updates.append(updates[0].model_copy(update={"body": "Keep five backups."}))
    for order in permutations(updates):
        *replacements, duplicate, other = classify_candidates(
            lesson_document(*order, matching, independent),
            packet,
            sections,
            Path("/project/MEMORY.md"),
            identity,
            supplied_section_ids=frozenset(s.identity for s in sections),
        )
        for update in replacements:
            assert update.disposition == "unsaved"
            if overlap and update.target.section_id == sections[0].identity:
                assert update.reason == "overlapping_replacement_targets"
            else:
                assert update.reason == "replacement_would_duplicate_rule"
        assert duplicate.duplicate_of in {p.proposal_id for p in replacements}
        assert other.disposition == "pending"


@pytest.mark.parametrize("comparison", [None, {}])
def test_extractor_must_supply_a_comparison_decision(comparison):
    candidate = {
        "title": "Policy",
        "body": "Read the checklist.",
        "basis": "adopted_decision",
        "evidence_ids": ["e-0"],
    }
    if comparison is not None:
        candidate["comparison"] = comparison
    with pytest.raises(ValueError, match="comparison"):
        LessonProposal.model_validate(candidate)


def test_headingless_replacement_retains_the_proposal_and_independent_add(identity):
    packet = packet_for(identity)
    (section,) = section_markdown("policy.md", b"- Require verbal approval.\n")
    update = LessonProposal(
        basis="adopted_decision",
        title="Approval",
        body="Use the checklist.",
        evidence_ids=("e-0",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id="e-0",
            authority_quote=packet.evidence[0].quote,
        ),
    )
    addition = LessonProposal(
        basis="adopted_decision",
        title="Ledger",
        body="Record decisions.",
        evidence_ids=("e-0",),
        comparison=LessonComparison(decision="compatible"),
    )
    replacement, added = classify_candidates(
        lesson_document(update, addition),
        packet,
        (section,),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
        supplied_section_ids=frozenset({section.identity}),
    )
    assert replacement.target.markdown == section.markdown
    assert replacement.markdown == "- Use the checklist."
    assert (added.disposition, added.operation) == ("pending", "add")


def test_one_or_thirty_review_rounds_preserve_the_same_complete_advice(identity):
    outputs = []
    reports = []
    for rounds in (1, 30):
        packet = packet_for(identity, rounds)
        candidate = compatible_lesson(
            title="Release checks",
            body=(
                "For releases after 2026-12-01:\n\n1. Verify the schema.\n2. Verify both consumers before deployment.\n\n"
                "For older releases keep the fallback.\nOne successful run is not independent evidence of reliability."
            ),
            evidence_ids=tuple(item.evidence_id for item in packet.evidence),
        )
        (proposal,) = classify_candidates(
            lesson_document(candidate),
            packet,
            (),
            Path("/project/.crewplane/memory/MEMORY.md"),
            identity,
        )
        outputs.append(proposal.markdown)
        report = LearningOutcome(
            identity=identity,
            summary_path="/run/summary.md",
            receipt_path="/run/memory-learning.json",
            extraction_status="succeeded",
            extraction_reason_code="completed",
            extraction_reason="Completed",
            proposals=(
                proposal.model_copy(
                    update={
                        "disposition": "saved",
                        "actual_paths": (proposal.intended_path,),
                    }
                ),
            ),
        )
        reports.append(render_learning(report))
        assert len(proposal.evidence) == rounds
    assert outputs[0] == outputs[1]
    (section,) = section_markdown("MEMORY.md", outputs[0].encode())
    assert section.markdown == outputs[0]
    assert not any(
        tag in section.markdown
        for tag in ("## Release checks", "Topic:", "crewplane:lesson")
    )
    assert reports[0] == reports[1]
    assert "2026-12-01" in outputs[0] and "both consumers" in outputs[0]
    assert "older releases" in outputs[0] and "not independent evidence" in outputs[0]
    assert "\n  For older releases keep the fallback." in outputs[0]
    assert "\n  - " not in outputs[0] and "\n  \n" not in outputs[0]
    assert "Review 0" not in outputs[0] and "Evidence:" not in reports[0]


def test_receipt_qualification_does_not_become_a_second_bullet(identity):
    packet = packet_for(identity, first_qualifications=("Enforcement is unverified.",))
    candidate = compatible_lesson(
        title="Staging checks",
        body="Run both checks on staging.\nKeep the production fallback.",
        evidence_ids=("e-0",),
    )
    (proposed,) = classify_candidates(
        lesson_document(candidate),
        packet,
        (),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
    )
    assert (
        proposed.markdown
        == "- Run both checks on staging.\n  Keep the production fallback."
    )
    assert "Enforcement is unverified." in proposed.qualifications
    with pytest.raises(ValueError, match="qualifications"):
        LessonProposal.model_validate(
            candidate.model_dump() | {"qualifications": ["Enforcement is unverified."]}
        )


@pytest.mark.parametrize(
    ("body", "expected", "disposition"),
    [
        (
            f"Check staging. {PARTIAL_VERIFICATION}",
            f"- Check staging. {PARTIAL_VERIFICATION}",
            "unsaved",
        ),
        (
            f"Keep two copies. ({PARTIAL_VERIFICATION})",
            f"- Keep two copies. ({PARTIAL_VERIFICATION})",
            "unsaved",
        ),
        (
            f"Example: `({PARTIAL_VERIFICATION})`",
            f"- Example: `({PARTIAL_VERIFICATION})`",
            "pending",
        ),
        (
            f"Example output:\n\n```text\n{PARTIAL_VERIFICATION}\n```",
            f"- Example output:\n\n  ```text\n  {PARTIAL_VERIFICATION}\n  ```",
            "pending",
        ),
        (
            f"Example: `{PARTIAL_VERIFICATION}`",
            f"- Example: `{PARTIAL_VERIFICATION}`",
            "pending",
        ),
        (
            f"Deploy to staging:\n1. Run checks.\n2. {PARTIAL_VERIFICATION}",
            f"- Deploy to staging:\n  1. Run checks.\n  2. {PARTIAL_VERIFICATION}",
            "unsaved",
        ),
        (
            f"Backups:\n1. Keep two copies.\n2. ### {PARTIAL_VERIFICATION}",
            f"- Backups:\n  1. Keep two copies.\n  2. ### {PARTIAL_VERIFICATION}",
            "unsaved",
        ),
        (
            f"Backups:\n1. Keep two copies.\n2. <h3>{PARTIAL_VERIFICATION}</h3>",
            f"- Backups:\n  1. Keep two copies.\n  2. <h3>{PARTIAL_VERIFICATION}</h3>",
            "unsaved",
        ),
        (
            f"Backups:\n1. Keep two copies.\n2. <p>{PARTIAL_VERIFICATION}</p>",
            f"- Backups:\n  1. Keep two copies.\n  2. <p>{PARTIAL_VERIFICATION}</p>",
            "unsaved",
        ),
        (
            f"Backups:\n1. Keep two copies.\n2. <div>{PARTIAL_VERIFICATION}</div>",
            f"- Backups:\n  1. Keep two copies.\n  2. <div>{PARTIAL_VERIFICATION}</div>",
            "unsaved",
        ),
        (
            f"Backups:\n1. Keep two copies.\n2. <li>{PARTIAL_VERIFICATION}</li>",
            f"- Backups:\n  1. Keep two copies.\n  2. <li>{PARTIAL_VERIFICATION}</li>",
            "unsaved",
        ),
        (
            f"<div><p>Keep two copies.</p></div>\n{PARTIAL_VERIFICATION}",
            f"- <div><p>Keep two copies.</p></div>\n  {PARTIAL_VERIFICATION}",
            "unsaved",
        ),
        (
            f"<div><p>Keep two copies.</p></div>\n<code>{PARTIAL_VERIFICATION}</code>",
            f"- <div><p>Keep two copies.</p></div>\n  <code>{PARTIAL_VERIFICATION}</code>",
            "pending",
        ),
        (
            f"Backups:\n<div><p>Keep two copies.</p>{PARTIAL_VERIFICATION}</div>",
            f"- Backups:\n  <div><p>Keep two copies.</p>{PARTIAL_VERIFICATION}</div>",
            "unsaved",
        ),
        (
            f"Backups:\n<div><p>Keep two copies.</p><code>{PARTIAL_VERIFICATION}</code></div>",
            f"- Backups:\n  <div><p>Keep two copies.</p><code>{PARTIAL_VERIFICATION}</code></div>",
            "pending",
        ),
        (
            f"Example:\n1. <div>{PARTIAL_VERIFICATION}</div>",
            f"- Example:\n  1. <div>{PARTIAL_VERIFICATION}</div>",
            "pending",
        ),
        (
            f"Backups:\n1. <li><code>{PARTIAL_VERIFICATION}</code></li>",
            f"- Backups:\n  1. <li><code>{PARTIAL_VERIFICATION}</code></li>",
            "pending",
        ),
        (
            f"Example:\n1. <p>{PARTIAL_VERIFICATION}</p>",
            f"- Example:\n  1. <p>{PARTIAL_VERIFICATION}</p>",
            "pending",
        ),
        (
            f"Backups:\n1. <p><code>{PARTIAL_VERIFICATION}</code></p>",
            f"- Backups:\n  1. <p><code>{PARTIAL_VERIFICATION}</code></p>",
            "pending",
        ),
        (
            f"Example:\n1. <h3>{PARTIAL_VERIFICATION}</h3>",
            f"- Example:\n  1. <h3>{PARTIAL_VERIFICATION}</h3>",
            "pending",
        ),
        (
            f"Backups:\n1. <h3><code>{PARTIAL_VERIFICATION}</code></h3>",
            f"- Backups:\n  1. <h3><code>{PARTIAL_VERIFICATION}</code></h3>",
            "pending",
        ),
        (
            f"Example:\n1. ### {PARTIAL_VERIFICATION}",
            f"- Example:\n  1. ### {PARTIAL_VERIFICATION}",
            "pending",
        ),
        (
            f"Backups:\n1. ### `{PARTIAL_VERIFICATION}`",
            f"- Backups:\n  1. ### `{PARTIAL_VERIFICATION}`",
            "pending",
        ),
        (
            f"Deploy:\n- Stage:\n  - **{PARTIAL_VERIFICATION}**",
            f"- Deploy:\n  - Stage:\n    - **{PARTIAL_VERIFICATION}**",
            "unsaved",
        ),
        (
            f"Example:\n1. {PARTIAL_VERIFICATION}",
            f"- Example:\n  1. {PARTIAL_VERIFICATION}",
            "pending",
        ),
        (
            f"**Example:**\n1. {PARTIAL_VERIFICATION}",
            f"- **Example:**\n  1. {PARTIAL_VERIFICATION}",
            "pending",
        ),
        (
            f"_Example_:\n1. {PARTIAL_VERIFICATION}",
            f"- _Example_:\n  1. {PARTIAL_VERIFICATION}",
            "pending",
        ),
        (
            f"`Example:`\n1. {PARTIAL_VERIFICATION}",
            f"- `Example:`\n  1. {PARTIAL_VERIFICATION}",
            "unsaved",
        ),
        (
            f"Check [staging][s].\n\n**{PARTIAL_VERIFICATION}**\n\n[s]: guide.md",
            f"- Check [staging][s].\n\n  **{PARTIAL_VERIFICATION}**\n\n  [s]: guide.md",
            "unsaved",
        ),
        (
            f"Check staging. {PARTIAL_VERIFICATION} Only during deploys.",
            f"- Check staging. {PARTIAL_VERIFICATION} Only during deploys.",
            "unsaved",
        ),
        (
            f"Example: <code>{PARTIAL_VERIFICATION}</code>",
            f"- Example: <code>{PARTIAL_VERIFICATION}</code>",
            "pending",
        ),
        (
            "Backups:\n<table>\n  <tbody><tr><td>Keep two copies.</td></tr></tbody>\n</table>",
            "- Backups:\n  <table>\n    <tbody><tr><td>Keep two copies.</td></tr></tbody>\n  </table>",
            "pending",
        ),
        (
            "Check staging. Verify  this **guidance** independently because a "
            "contributing\ninvocation failed.",
            "- Check staging. Verify  this **guidance** independently because a "
            "contributing\n  invocation failed.",
            "unsaved",
        ),
    ],
    ids=[
        "explicit advice",
        "parenthesized advice",
        "parenthesized example in code",
        "fenced code",
        "inline code",
        "numbered procedure",
        "heading in procedure",
        "html heading in procedure",
        "html paragraph in procedure",
        "html div in procedure",
        "html list item in procedure",
        "trailing prose after html div",
        "protected code after html div",
        "html div after nested paragraph",
        "protected code after nested paragraph",
        "html div in example",
        "code in html list item",
        "html paragraph in example",
        "code in html paragraph",
        "html heading in example",
        "code in html heading",
        "heading in example",
        "code in heading",
        "nested procedure",
        "example list",
        "bold example label",
        "italic example label",
        "code label",
        "reference",
        "following condition",
        "html code",
        "clean multiline table",
        "formatted reminder",
    ],
)
def test_failed_invocation_preserves_authored_markdown_and_blocks_echoed_prose(
    identity, body, expected, disposition
):
    candidate = compatible_lesson(
        title="Staging checks", body=body, evidence_ids=("e-0",)
    )
    (proposal,) = classify_candidates(
        lesson_document(candidate),
        packet_for(identity, first_qualifications=(PARTIAL_VERIFICATION,)),
        (),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
    )
    assert proposal.markdown == expected
    assert PARTIAL_VERIFICATION in proposal.qualifications
    assert proposal.disposition == disposition


@pytest.mark.parametrize(
    "decision", ["compatible", "equivalent", "unsupported", "conflict", "replace"]
)
def test_scoped_comparison_uses_host_section_references(identity, decision):
    (section,) = section_markdown("policy.md", b"- Only on staging, run one check.\n")
    packet = packet_for(
        identity,
        text=replacement_decision(section.markdown, "On staging, run both checks."),
    )
    comparison = LessonComparison(
        decision=decision,
        section_ids=(section.identity,),
        authority_evidence_id="e-0" if decision == "replace" else None,
        authority_quote=packet.evidence[0].quote if decision == "replace" else "",
        explanation="Staging requires one check, the new release requests two.",
        missing_decision="Confirm which staging policy applies."
        if decision == "conflict"
        else "",
    )
    candidate = LessonProposal(
        basis="adopted_decision",
        title="Additional release checks",
        body="On staging, run both checks.",
        evidence_ids=("e-0",),
        comparison=comparison,
    )
    proposals = classify_candidates(
        lesson_document(candidate),
        packet,
        (section,),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
        supplied_section_ids=frozenset({section.identity}),
    )
    if decision == "unsupported":
        assert proposals == ()
        return
    (proposal,) = proposals
    assert (
        proposal.disposition
        == {
            "compatible": "pending",
            "replace": "pending",
            "equivalent": "duplicate",
            "conflict": "unsaved",
        }[decision]
    )
    assert proposal.operation == ("update" if decision == "replace" else "add")
    if decision == "replace":
        assert proposal.target.section_id == section.identity
        assert proposal.markdown == "- On staging, run both checks."
        assert (
            proposal.permission_id is None
        )  # Semantic output cannot grant filesystem ownership.
    if decision == "conflict":
        assert proposal.conflicting_sections[0].content_digest == digest_payload(
            section.content
        )
        assert proposal.comparison.missing_decision


@pytest.mark.parametrize(
    "link,disposition",
    [("topics/guide.md", "duplicate"), ("topics/other.md", "pending")],
)
def test_replacement_comparison_resolves_links_from_the_destination(
    identity, link, disposition
):
    (section,) = section_markdown(
        "topics/release.md", b"- Read the [guide](../guide.md).\n"
    )
    packet = packet_for(
        identity,
        text=replacement_decision(section.markdown, "Read the [guide](guide.md)."),
    )
    candidate = LessonProposal(
        basis="adopted_decision",
        title="Release checks",
        body="Read the [guide](guide.md).",
        evidence_ids=("e-0",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id="e-0",
            authority_quote=packet.evidence[0].quote,
        ),
    )

    addition = compatible_lesson(
        title="Release checks",
        body=f"Read the [**guide**]({link}).",
        evidence_ids=("e-0",),
    )
    memory = Path("/project/.crewplane/memory")
    proposal, added = classify_candidates(
        lesson_document(candidate, addition),
        packet,
        (section,),
        memory / "MEMORY.md",
        identity,
        supplied_section_ids=frozenset({section.identity}),
    )

    assert proposal.disposition == "pending"
    assert proposal.intended_path == str(memory / "topics/release.md")
    assert added.disposition == disposition


@pytest.mark.parametrize("omitted", [True, False])
def test_replacement_needs_the_complete_supplied_rule(identity, omitted):
    from crewplane.cli.memory import learning

    details = b" Keep archived copies." * 400 if omitted else b""
    (target,) = section_markdown(
        "billing.md", b"- In billing, keep two copies." + details + b"\n"
    )
    advice = "Keep three copies for billing."
    decision = "Billing has approved increasing the copy count from two to three."
    packet = packet_for(identity, text=f"## Decisions\n\n- {decision}")
    context, supplied = learning.baseline_context((target,), packet)
    assert (target.path in context) is not omitted
    assert (target.identity in context) is not omitted
    update = LessonProposal(
        basis="adopted_decision",
        title="Retention",
        body=advice,
        evidence_ids=("e-0",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(target.identity,),
            authority_evidence_id="e-0",
            authority_quote=decision,
        ),
    )
    added = compatible_lesson(
        title="Manuals", body="Print the manual.", evidence_ids=("e-0",)
    )
    same = added.model_copy(update={"body": "Keep **three** copies for billing."})
    if omitted:
        with pytest.raises(ValueError, match="supplied"):
            classify_candidates(
                lesson_document(update, same, added),
                packet,
                (target,),
                Path("/project/.crewplane/memory/MEMORY.md"),
                identity,
                supplied_section_ids=supplied,
            )
        return
    proposed, repeated, independent = classify_candidates(
        lesson_document(update, same, added),
        packet,
        (target,),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
        supplied_section_ids=supplied,
    )
    assert proposed.disposition == "pending"
    assert not proposed.reason
    assert (
        proposed.markdown == "- " + advice
        and proposed.target.markdown == target.markdown
    )
    assert repeated.duplicate_of == proposed.proposal_id
    assert independent.disposition == "pending"


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown_section",
        "missing_authority",
        "uncited",
        "different_quote",
        "joined_spans",
    ],
)
def test_replacement_cannot_invent_host_references(identity, mutation):
    packet = packet_for(identity, rounds=2 if mutation == "uncited" else 1)
    if mutation == "joined_spans":
        (item,) = packet.evidence
        item = item.model_copy(
            update={"quote_spans": ((0, 8), (19, len(item.excerpt)))}
        )
        packet = packet.model_copy(update={"evidence": (item,)})
    (section,) = section_markdown("policy.md", b"- Keep the old rule.\n")
    comparison = LessonComparison(
        decision="replace",
        section_ids=("f" * 64 if mutation == "unknown_section" else section.identity,),
        authority_evidence_id="absent" if mutation == "missing_authority" else "e-0",
        authority_quote="Never observed."
        if mutation == "different_quote"
        else packet.evidence[0].quote,
    )
    candidate = LessonProposal(
        basis="adopted_decision",
        title="Rule",
        body="Use a different rule.",
        evidence_ids=("e-1",) if mutation == "uncited" else ("e-0",),
        comparison=comparison,
    )
    with pytest.raises(ValueError):
        classify_candidates(
            lesson_document(candidate),
            packet,
            (section,),
            Path("/project/.crewplane/memory/MEMORY.md"),
            identity,
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"decision": "replace"},
        {"decision": "conflict", "section_ids": ("a" * 64,)},
        {
            "decision": "conflict",
            "section_ids": ("a" * 64,),
            "explanation": "  ",
            "missing_decision": "Decide which staging check is required.",
        },
        {"decision": "equivalent", "section_ids": ("a" * 64, "a" * 64)},
    ],
)
def test_incomplete_semantic_decisions_are_rejected(payload):
    document = {
        "schema_version": SCHEMA_VERSION,
        "lessons": [
            {
                "title": "Staging checks",
                "body": "Run a staging check.",
                "basis": "adopted_decision",
                "evidence_ids": ["e-0"],
                "comparison": payload,
            }
        ],
    }
    with pytest.raises(ValueError, match="comparison"):
        parse_candidates(f"```crewplane-memory-candidates\n{json.dumps(document)}\n```")


def test_unicode_prose_separators_do_not_create_new_markdown_lines(identity):
    packet = packet_for(identity)
    body = "Keep this sentence.\u2028Keep this text too.\x85Both are prose."
    candidate = compatible_lesson(
        title="Only in the receipt",
        body=body,
        tags=("Invisible topic",),
        evidence_ids=("e-0",),
    )
    (proposal,) = classify_candidates(
        lesson_document(candidate),
        packet,
        (),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
    )
    assert proposal.markdown == "- " + body
    assert proposal.title == "Only in the receipt"
    assert proposal.topic == "Invisible topic"
    (section,) = section_markdown("MEMORY.md", proposal.markdown.encode())
    assert section.line == section.end_line == 1


@pytest.mark.parametrize(("prefix", "indent"), LIST_ITEM_PREFIXES)
@pytest.mark.parametrize("nested", [False, True])
def test_learned_advice_matches_equivalent_authored_outer_list_markers(
    identity, prefix, indent, nested
):
    body = "Retain a queue lease."
    if nested:
        body += "\n\n- Never reset it during backup.\n  - Check the owner."
    authored = prefix + body.replace("\n", "\n" + " " * indent)
    (section,) = section_markdown("MEMORY.md", authored.encode())
    candidate = compatible_lesson(title="Lease", body=body, evidence_ids=("e-0",))
    (proposal,) = classify_candidates(
        lesson_document(candidate),
        packet_for(identity),
        (section,),
        Path("/project/.crewplane/memory/MEMORY.md"),
        identity,
    )
    assert proposal.disposition == "duplicate" and proposal.reason == "already_present"
    assert section.markdown == authored


@pytest.mark.parametrize("marker", ["*", "1.", "123456789."])
def test_outer_marker_comparison_preserves_code_tabs_and_nested_structure(marker):
    body = "Retain the lease.\n\n- Verify it.\n- Keep the owner.\n\n```text\n\tliteral\tvalue\n```"
    canonical = "- " + body.replace("\n", "\n  ")
    authored = marker + " " + body.replace("\n", "\n" + " " * (len(marker) + 1))
    sections = section_markdown("MEMORY.md", authored.encode())
    matcher = LessonMatcher(sections)
    reindented = canonical.replace("\n  - ", "\n    - ")
    nested = canonical.replace("  - Keep the owner.", "    - Keep the owner.")

    assert matcher.find_matching_advice("MEMORY.md", canonical) == sections
    assert matcher.find_matching_advice("MEMORY.md", reindented) == sections
    assert not matcher.find_matching_advice("MEMORY.md", nested)
    assert not matcher.find_matching_advice("MEMORY.md", canonical.expandtabs())


@pytest.mark.parametrize(
    ("authored", "operative"),
    [
        (
            "*   Retain the lease.\n    \n    \t- Never release during backup.",
            "- Retain the lease.\n  \n  \t- Never release during backup.",
        ),
        (
            "-    Retain the lease.\n    - Never release during backup.",
            "- Retain the lease.\n    - Never release during backup.",
        ),
    ],
    ids=["indented-code", "lazy-paragraph"],
)
def test_outer_marker_comparison_cannot_promote_literal_or_lazy_text(
    authored, operative
):
    assert LessonMatcher(()).proposal_key("MEMORY.md", authored) != LessonMatcher(
        ()
    ).proposal_key("MEMORY.md", operative)
