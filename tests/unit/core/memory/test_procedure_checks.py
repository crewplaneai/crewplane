import pytest

from crewplane.core.memory import markdown, procedure_checks
from crewplane.core.memory.check_matching import CheckReference


def test_wrapper_keeps_step_numbers_added_later_in_the_same_run():
    references = {0: CheckReference(numbers={"1": 0})}

    runs, incomplete, wrappers, spans = procedure_checks.step_runs(
        children={-1: [0, 10, 20], 10: [11]},
        steps={0: "1", 20: "2"},
        ends={-1: 30, 0: 10, 10: 20, 11: 20, 20: 30},
        qualifications=set(),
        restriction_wrappers=set(),
        independent=set(),
        check_references=references,
        check_sections={11: "1"},
        substantive_headings={11},
        platform_sections=set(),
        enclosing_steps=dict.fromkeys((0, 10, 11, 20)),
        named_exceptions={},
        check_items={},
        auxiliary=set(),
        check_heading_references={},
        failure_sections=set(),
        deferred={},
    )

    assert runs == {0: 30}
    assert incomplete == set()
    assert wrappers == {10: {0: {"1", "2"}}}
    assert tuple(spans[0].items()) == ((11, 20), (10, 11))
    assert references == {}


def test_ineligible_wrapper_probe_does_not_add_its_prerequisite():
    _, incomplete, wrappers, spans = procedure_checks.step_runs(
        children={-1: [0, 10, 20], 10: [11]},
        steps={0: "1"},
        ends={-1: 30, 0: 10, 10: 20, 11: 20, 20: 30},
        qualifications=set(),
        restriction_wrappers=set(),
        independent=set(),
        check_references={0: CheckReference(numbers={"1": 0})},
        check_sections={11: "3", 20: "1"},
        substantive_headings={11, 20},
        platform_sections=set(),
        enclosing_steps=dict.fromkeys((0, 10, 11, 20)),
        named_exceptions={},
        check_items={},
        auxiliary=set(),
        check_heading_references={10: CheckReference(numbers={"2": 10})},
        failure_sections=set(),
        deferred={},
    )

    assert incomplete == set()
    assert wrappers == {}
    assert spans == {0: {20: 30}}


def test_span_reservations_include_wrapper_and_failure_dependencies_across_owners(
    monkeypatch,
):
    matched = {0: {10: 12}, 11: {14: 15}, 16: {18: 19}, 20: {30: 32}}

    def resolve():
        return procedure_checks.resolve_check_spans(
            matched=matched,
            owners={0, 20},
            qualifications={11, 13},
            failures={16},
            parents={10: 1, 16: 1},
            ends={10: 16, 13: 14, 16: 17},
            wrapper_qualifications={10: {13}},
        )

    monkeypatch.setattr(markdown, "MAX_EXPANDED_SECTION_BYTES", 5 * 128)
    with pytest.raises(markdown.SectionBudgetExceeded, match="preparation budget"):
        resolve()

    monkeypatch.setattr(markdown, "MAX_EXPANDED_SECTION_BYTES", 6 * 128)
    spans = resolve()
    assert tuple(spans[0].items()) == ((10, 12), (16, 17), (18, 19), (13, 14), (14, 15))
    assert spans[20] == {30: 32}
