"""Validate one selector batch against the exact offered IDs."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from crewplane.core.memory import recall
from crewplane.core.memory.query import MemoryQuery
from tests.helpers.memory import compatible_lesson
from tests.helpers.memory_runtime import recall_document
from tests.helpers.project_memory import markdown_role


def role_with_lessons():
    return markdown_role(
        "Inspect payment policies.",
        compatible_lesson(title="Charges", body="Keep a single retry key."),
        compatible_lesson(title="Limits", body="Limit retries before the deadline."),
        compatible_lesson(title="Unused", body="Keep the invoice format."),
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "unknown",
        "duplicate",
        "repeated-section",
        "foreign",
        "field",
        "schema",
        "two-blocks",
        "extra-fence",
        "unclosed",
        "duplicate-field",
    ],
)
def test_malformed_batch_is_rejected_in_full(fault):
    role = role_with_lessons()
    rank = Mock(side_effect=AssertionError("Small collections must bypass ranking"))
    request = recall.recall_request((role, replace(role, role="reviewer")), rank)
    first, second, third = request.membership["t0"]
    assert json.loads(request.candidates)[2]["section_id"] == third
    assert request.membership["t1"] == (first, second, third)
    rows = [
        {"target_id": "t0", "section_ids": [first]},
        {"target_id": "t1", "section_ids": []},
    ]
    if fault == "missing":
        rows.pop()
    if fault == "unknown":
        rows[1]["target_id"] = "t2"
    if fault == "duplicate":
        rows.append(rows[1])
    if fault == "repeated-section":
        rows[1]["section_ids"] = [second, second]
    if fault == "foreign":
        rows[1]["section_ids"] = ["f" * 64]
    if fault == "field":
        rows[1]["content"] = "A model-authored rule."
    response = recall_document(rows)
    if fault == "schema":
        response = response.replace('"1.0"', '"2.0"')
    if fault == "two-blocks":
        response += "\n" + response
    if fault == "extra-fence":
        response = "```text\nUse my rewritten rule.\n```\n" + response
    if fault == "unclosed":
        response = response.removesuffix("```")
    if fault == "duplicate-field":
        response = response.replace('"selections":', '"selections": [], "selections":')
    with pytest.raises(ValueError):
        request.resolve(response)


def test_unicode_separator_in_preamble_preserves_closed_recall_fence():
    request = recall.recall_request((role_with_lessons(),), Mock())
    response = recall_document([{"target_id": "t0", "section_ids": ["m0"]}])

    (selection,) = request.resolve("Report\u2028summary\n" + response)

    assert selection.selected == request.roles[0].corpus.sections[:1]


def test_unicode_separator_in_preamble_cannot_close_recall_fence():
    request = recall.recall_request((role_with_lessons(),), Mock())
    response = recall_document([{"target_id": "t0", "section_ids": []}])

    with pytest.raises(ValueError, match="Unclosed recall response fence"):
        request.resolve("Report\u2028summary\n" + response.removesuffix("```"))


@pytest.mark.parametrize(
    "padding", ["\n" * 70_000, "*x* " * 100_000], ids=["lines", "markup"]
)
def test_dense_response_is_rejected_before_tokenization(monkeypatch, padding):
    from markdown_it import MarkdownIt

    from crewplane.core.memory.markdown import SectionBudgetExceeded

    request = recall.recall_request((role_with_lessons(),), Mock())
    response = recall_document([{"target_id": "t0", "section_ids": []}])
    monkeypatch.setattr(MarkdownIt, "parse", Mock(side_effect=AssertionError))
    with pytest.raises(SectionBudgetExceeded):
        request.resolve(padding + "\n" + response)


def test_ineligible_role_keeps_its_position_in_full_and_ranked_recall(monkeypatch):
    role = role_with_lessons()
    inactive = replace(role, role="reviewer", query=MemoryQuery(), task_inputs=())
    roles = (inactive, role)
    full = recall.recall_request(roles, Mock())
    monkeypatch.setattr(recall, "RECALL_CANDIDATE_CHARS", len(full.candidates) - 1)
    ranking = {"t1": (role.corpus.sections[0].identity,)}
    ranked = recall.recall_request(roles, Mock(return_value=(role.corpus, ranking)))

    response = recall_document([{"target_id": "t1", "section_ids": ["m0"]}])
    for request in (full, ranked):
        reviewer, executor = request.resolve(response)
        assert reviewer.retrieval_mode == "none"
        assert executor.selected == role.corpus.sections[:1]


def test_large_collection_retains_balanced_target_membership(monkeypatch):
    role = role_with_lessons()
    reviewer = replace(role, role="reviewer")
    first, second, third = (s.identity for s in role.corpus.sections)
    all_lessons = recall.recall_request((role,), Mock())
    allowance = len(all_lessons.candidates.rsplit("},{", 1)[0]) + 2
    monkeypatch.setattr(recall, "RECALL_CANDIDATE_CHARS", allowance)
    request = recall.recall_request(
        (role, reviewer),
        Mock(return_value=(role.corpus, {"t0": (second, third), "t1": (first,)})),
    )
    assert len(request.candidates) <= allowance
    assert request.section_ids == {"m0": second, "m1": first}
    assert request.membership == {"t0": ("m0",), "t1": ("m1",)}
    tasks = json.loads(request.variables()["memory_tasks"])
    assert [t["candidate_ids"] for t in tasks["targets"]] == [["m0"], ["m1"]]
    assert [s["section_id"] for s in json.loads(request.candidates)] == ["m0", "m1"]
    rows = [
        {"target_id": "t0", "section_ids": ["m1"]},
        {"target_id": "t1", "section_ids": []},
    ]
    with pytest.raises(ValueError, match="ineligible"):
        request.resolve(recall_document(rows))
    rows[0]["section_ids"] = ["m0"]
    rows[1]["section_ids"] = ["m1"]
    executor, review = request.resolve(recall_document(rows))
    assert executor.selected == (role.corpus.sections[1],)
    assert review.selected == (role.corpus.sections[0],)
    monkeypatch.setattr(recall, "RECALL_CANDIDATE_CHARS", 10)
    selections = recall.recall_request(
        (role,), Mock(return_value=(role.corpus, {"t0": (first,)}))
    )
    assert selections == recall.empty_selections((role,))


def test_ranked_candidates_skip_oversized_lessons_without_spending_an_id(monkeypatch):
    role = markdown_role(
        "Inspect payment policies.",
        compatible_lesson(title="Charges", body="Keep the retry key. " * 40),
        compatible_lesson(title="Limits", body="Limit retries."),
    )
    large, small = role.corpus.sections
    ranking = {"t0": (large.identity, small.identity)}
    monkeypatch.setattr(recall, "RECALL_CANDIDATE_CHARS", 300)

    request = recall.recall_request((role,), Mock(return_value=(role.corpus, ranking)))

    assert request.section_ids == {"m0": small.identity}
    assert request.membership == {"t0": ("m0",)}


def test_deadline_expiring_during_ranking_aborts_recall(monkeypatch):
    from crewplane.core.memory import policy

    role = role_with_lessons()
    clock = Mock()
    clock.monotonic.return_value = 1.0
    monkeypatch.setattr(policy, "time", clock)
    monkeypatch.setattr(recall, "RECALL_CANDIDATE_CHARS", 10)

    def rank(corpus, queries):
        clock.monotonic.return_value = 2.0
        return corpus, dict.fromkeys(queries, ())

    with pytest.raises(TimeoutError, match="compilation deadline"):
        recall.recall_request((role,), rank, deadline=2.0)


def test_small_collection_recall_does_not_require_search_terms():
    task = "Should we use ‘we’ or ‘you’?"
    role = markdown_role(
        task,
        compatible_lesson(title="Voice", body="Address the reader directly."),
    )
    assert not role.query.terms
    request = recall.recall_request((role,), Mock())
    assert task in request.variables()["memory_tasks"]
    (selection,) = request.resolve(
        recall_document([{"target_id": "t0", "section_ids": ["m0"]}])
    )
    assert selection.selected == role.corpus.sections


def test_preference_order_and_limits_are_applied_without_scores():
    role = replace(role_with_lessons(), max_records=2)
    request = recall.recall_request((role,), Mock())
    ids = request.membership["t0"]
    (selection,) = request.resolve(
        recall_document([{"target_id": "t0", "section_ids": ids[::-1]}])
    )
    assert [s.identity for s in selection.selected] == [
        role.corpus.sections[i].identity for i in (2, 1)
    ]
    assert selection.retrieval_mode == "model"
    assert not selection.ranks and selection.numerical_identity is None


def test_shared_inputs_and_unrestricted_candidates_are_sent_once(monkeypatch):
    role = role_with_lessons()
    request = recall.recall_request(
        tuple(replace(role, item_index=i) for i in range(200)), Mock()
    )
    variables = request.variables()
    tasks = json.loads(variables["memory_tasks"])
    assert len(tasks["targets"]) == 200
    assert variables["memory_tasks"].count("Inspect payment policies.") == 1
    assert all("candidate_ids" not in task for task in tasks["targets"])
    assert all(
        task["inputs"] == tasks["targets"][0]["inputs"] for task in tasks["targets"]
    )
    size = sum(map(len, variables.values()))
    monkeypatch.setattr(recall, "RECALL_REQUEST_CHARS", size + 10)
    assert request.variables(instruction_chars=10) == variables
    with pytest.raises(ValueError, match="budget"):
        request.variables(instruction_chars=11)
    monkeypatch.setattr(recall, "RECALL_REQUEST_CHARS", 1)
    with pytest.raises(ValueError, match="shared recall inputs"):
        request.variables()
