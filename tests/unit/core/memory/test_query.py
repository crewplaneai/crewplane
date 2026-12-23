import unicodedata

import pytest
from pydantic import ValidationError

from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.policy import MAX_QUERY_CHARS
from crewplane.core.memory.query import (
    CapturedFileContribution,
    QueryContribution,
    QueryExclusion,
    build_query,
    extend_token_edge,
    join_token_edges,
    normalized_token_ranges,
    token_edge,
)


def contribution(kind, source, text):
    return QueryContribution(kind=kind, source=source, text=text)


def test_allocation_keeps_source_order_and_substitution_adjacency():
    query = build_query(
        (
            contribution("literal", "task1", "Do not change "),
            contribution("variable", "value", "src/retry.py"),
            contribution("literal", "task2", " before 2026-11-16."),
        )
    )
    assert query.text == "Do not change src/retry.py before 2026-11-16."
    assert query.facets[0].text == query.text
    assert [item.source for item in query.facets[0].ranges] == [
        "task1",
        "value",
        "task2",
    ]
    assert "not" in query.terms


def test_truncated_file_prefix_breaks_identifier_adjacency_in_frozen_query():
    query = build_query(
        (
            CapturedFileContribution(
                kind="file", source="file", text="src/", source_chars=20
            ),
            QueryContribution(
                kind="variable", source="value", text="retry.py", joins_previous=True
            ),
        )
    )
    assert query.text == "src/ retry.py"
    assert "src/retry.py" not in query.identifiers
    assert (
        query.semantic_payload() == build_query(query.contributions).semantic_payload()
    )


def test_exclusion_positions_follow_retained_prefixes_before_character_omissions():
    excluded = QueryExclusion(source="env", reason="private", before_contribution=2)
    query = build_query(
        (
            contribution("literal", "task", "read"),
            contribution("variable", "empty", ""),
            CapturedFileContribution(
                kind="file", source="file", text="log", source_chars=8, source_start=5
            ),
        ),
        (excluded,),
    )

    assert query.exclusions == (
        QueryExclusion(source="env", reason="private", before_contribution=1),
        QueryExclusion(source="file", reason="query character limit", start=8, end=13),
    )


@pytest.mark.parametrize(
    ("prefix_end", "tail", "expected"),
    [
        ("src/retry.py", "c", ()),
        ("src/retry.py/", "cache", ()),
        ("src/retry.py", "．ｃ", ()),
        ("src/retry.py", ". ", ("src/retry.py",)),
        ("src/retry.py", " ", ("src/retry.py",)),
    ],
)
def test_character_limit_admits_only_complete_identifiers(prefix_end, tail, expected):
    from tests.experiments.memory.record_reference.selection import MemorySelection

    prefix = " " * (MAX_QUERY_CHARS - len(prefix_end)) + prefix_end
    query = build_query((contribution("literal", "task", prefix + tail),))
    selection = MemorySelection(
        node_id="work",
        role="executor",
        query=query,
        max_records=5,
        max_chars=8000,
        append_after_fragment_count=0,
    )
    frozen = MemorySelection.model_validate_json(selection.model_dump_json()).query

    assert frozen.text == frozen.facets[0].text == prefix
    assert frozen.examined_chars == MAX_QUERY_CHARS
    assert frozen.identifiers_for_facets(frozen.facets) == expected


@pytest.mark.parametrize("tail", ["c", "."])
def test_character_limit_cannot_complete_identifier_before_omitted_substitution(
    monkeypatch, tail
):
    from crewplane.core.memory import query_allocation

    prefix = "src/retry.py"
    monkeypatch.setattr(query_allocation, "CLASS_CHAR_LIMITS", (len(prefix), 0, 0))
    query = build_query(
        (
            contribution("literal", "task", prefix),
            QueryContribution(
                kind="variable", source="first", text=tail, joins_previous=True
            ),
            QueryContribution(
                kind="variable", source="second", text="cache", joins_previous=True
            ),
        )
    )

    assert query.text == prefix
    assert query.identifiers_for_facets(query.facets) == ()
    assert (
        build_query(query.contributions).semantic_payload() == query.semantic_payload()
    )


def test_disjoint_fragments_keep_words_and_authored_ranges():
    query = build_query(
        (
            contribution("literal", "left", "backup"),
            contribution("literal", "right", "restore"),
        )
    )
    (facet,) = query.facets
    assert facet.text == "backup restore"
    assert facet.terms == ("backup", "restore")
    assert [(r.source, r.start, r.end) for r in facet.ranges] == [
        ("left", 0, 6),
        ("right", 0, 7),
    ]


def test_frozen_query_replays_current_fragment_separation():
    from tests.experiments.memory.record_reference.selection import MemorySelection

    contributions = (
        contribution("literal", "left", "backup"),
        contribution("literal", "right", "restore"),
    )
    query = build_query(contributions)
    selection = MemorySelection(
        node_id="work",
        role="executor",
        query=query,
        max_records=5,
        max_chars=8000,
        append_after_fragment_count=0,
    )
    assert (
        MemorySelection.model_validate_json(selection.model_dump_json()).query == query
    )

    payload = selection.model_dump(mode="json")
    frozen_query = payload["query"]
    facet = frozen_query["facets"][0]
    joined = build_query((contribution("literal", "left", "backuprestore"),))
    facet["text"] = joined.facets[0].text
    facet["terms"] = list(joined.facets[0].terms)
    facet["facet_id"] = digest_payload(
        {"text": facet["text"], "ranges": facet["ranges"]}
    )
    with pytest.raises(ValidationError, match="frozen eligible contributions"):
        MemorySelection.model_validate(payload)


def test_joined_plain_word_is_eligible():
    parts = (
        contribution("literal", "task", "in"),
        QueryContribution(
            kind="variable", source="suffix", text="it", joins_previous=True
        ),
    )
    query = build_query(parts)
    assert query.terms == query.facets[0].terms == ("init",)
    assert query.identifiers == ()

    disjoint = (parts[0], parts[1].model_copy(update={"joins_previous": False}))
    assert build_query(disjoint).terms == ()


def test_joined_identifier_admits_components():
    for prefix, suffix, component in (
        ("src/re", "try.py", "retry"),
        ("src/getFi", "lePath.py", "file"),
    ):
        parts = (
            contribution("literal", "task", prefix),
            QueryContribution(
                kind="variable", source="suffix", text=suffix, joins_previous=True
            ),
        )
        current = build_query(parts)
        literal = build_query((contribution("literal", "task", prefix + suffix),))
        assert current.facets[0].terms == literal.facets[0].terms
        assert current.identifiers_for_facets(current.facets) == literal.identifiers
        assert component in current.terms


def test_retained_facet_keeps_only_its_own_identifier_mentions():
    query = build_query(
        (
            contribution("literal", "first", "OnlyCamel. "),
            contribution("identifier", "node", "build"),
            contribution("literal", "last", " onlycamel"),
        )
    )
    assert query.identifiers_for_facets(query.facets) == ("onlycamel", "build")
    assert query.identifiers == ("onlycamel", "build")
    assert query.identifiers_for_facets((query.facets[1],)) == ("build",)


def test_later_authored_mention_removes_identifier_only_status_in_first_seen_order():
    query = build_query(
        (
            contribution("identifier", "node", "deploy build release"),
            contribution("literal", "task", "stage BUILD"),
        )
    )

    assert query.terms == ("deploy", "build", "release", "stage")
    assert query.identifier_only_terms == ("deploy", "release")
    assert query.task_terms == {"stage", "build"}


def test_balanced_facets_clip_source_ranges_and_apply_cuts_only_at_outer_edges():
    text = "Alpha. Beta. Gamma. Delta. Epsilon."
    query = build_query(
        (
            QueryContribution(
                kind="literal",
                source="task",
                source_start=7,
                text=text,
                starts_in_cut_token=True,
                cut_token=True,
            ),
        )
    )

    assert [facet.text for facet in query.facets] == [
        "Alpha. Beta. ",
        "Gamma. ",
        "Delta. ",
        "Epsilon.",
    ]
    assert [facet.terms for facet in query.facets] == [
        ("beta",),
        ("gamma",),
        ("delta",),
        (),
    ]
    for facet, (start, end) in zip(
        query.facets, [(7, 20), (20, 27), (27, 34), (34, 42)], strict=True
    ):
        ranges = [{"source": "task", "start": start, "end": end}]
        assert [span.model_dump() for span in facet.ranges] == ranges
        assert facet.facet_id == digest_payload({"text": facet.text, "ranges": ranges})


def test_facet_cut_offsets_restart_at_disjoint_runs_and_preserve_source_ranges():
    query = build_query(
        (
            QueryContribution(
                kind="literal", source="task", text="Backup. Restore", source_start=7
            ),
            QueryContribution(
                kind="variable",
                source="value",
                text="backup logs",
                source_start=21,
                starts_in_cut_token=True,
            ),
        )
    )

    first, second = query.facets
    assert first.terms == ("backup",)
    assert second.text == "Restore backup logs"
    assert second.terms == ("restore", "logs")
    assert [(span.source, span.start, span.end) for span in second.ranges] == [
        ("task", 15, 22),
        ("value", 21, 32),
    ]


def test_twenty_files_cannot_displace_authored_terms():
    authored = " ".join(f"intent{i}" for i in range(96))
    files = tuple(
        contribution(
            "file", f"file{i}", " ".join(f"file{i}term{j}" for j in range(200))
        )
        for i in range(20)
    )
    query = build_query((contribution("literal", "task", authored), *files))
    assert set(authored.split()) <= set(query.terms)
    assert len(query.terms) == 256
    assert query.text.startswith(authored)
    assert all(
        item.start is not None and item.end is not None for item in query.exclusions
    )


def test_unused_capacity_goes_to_direct_input_without_changing_original_unicode():
    original = "cafe\u0301\r\n" * 6000
    query = build_query(
        (
            contribution("literal", "task", "Answer: "),
            contribution("input", "question", original),
        )
    )
    assert query.examined_chars == 32000
    assert query.contributions[1].text == original[:31992]
    assert query.exclusions[0].end == len(original)


def test_many_clauses_coalesce_without_omission_or_template_parsing():
    text = "One. Two. Three. Four. Five. Six."
    query = build_query(
        (
            contribution("literal", "task", text),
            contribution("input", "opaque", "{{env:SECRET}} not an instruction"),
        )
    )
    assert len(query.facets) == 4
    assert (
        "".join(item.text for item in query.facets)
        == text + " {{env:SECRET}} not an instruction"
    )
    assert query.text == text + " {{env:SECRET}} not an instruction"
    assert "{{env:SECRET}}" in query.text
    assert not query.exclusions


def test_repeated_terms_and_empty_context():
    query = build_query(
        (contribution("literal", "task", "retry retry CAFÉ cafe\u0301"),)
    )
    assert query.terms == ("retry", "café")
    assert build_query(()).facets == ()


def test_normalized_tokens_do_not_report_nonexistent_lexical_omissions():
    for composed, decomposed in (
        ("café", "cafe\u0301"),
        ("άλφα", "α\u0301λφα"),
        ("각", "\u1100\u1161\u11a8"),
        ("ffi", "\ufb03"),
    ):
        queries = [
            build_query((contribution("literal", "task", text),))
            for text in (composed, decomposed)
        ]
        assert queries[0].terms == queries[1].terms == (composed,)
        assert all(not query.exclusions for query in queries)


def test_compatibility_expansions_and_cuts_keep_authored_offsets():
    text = "ﬃ cafe\u0301 file"
    assert tuple(normalized_token_ranges(text)) == (
        ("ffi", 0, 1),
        ("café", 2, 7),
        ("file", 8, 12),
    )
    assert tuple(normalized_token_ranges(text, (6,))) == (
        ("ffi", 0, 1),
        ("file", 8, 12),
    )


def test_joiner_before_a_mark_stops_edge_composition():
    mark = token_edge("\uff9e")
    closed = extend_token_edge(mark, "a")

    assert mark != closed
    assert closed == join_token_edges(mark, "word")
    assert extend_token_edge(closed, "\u0301") == closed
    assert join_token_edges(token_edge("./"), mark) == "boundary"


def test_omitted_joined_token_records_both_source_ranges():
    prefix = " ".join(f"term{i}" for i in range(256)) + " "
    query = build_query(
        (
            contribution("literal", "task", prefix + "cafe"),
            QueryContribution(
                kind="variable",
                source="accent",
                text="\u0301",
                joins_previous=True,
                source_start=7,
            ),
        )
    )
    assert "café" not in query.terms
    assert [(item.source, item.start, item.end) for item in query.exclusions] == [
        ("task", len(prefix), len(prefix) + 4),
        ("accent", 7, 8),
    ]


def test_over_budget_decomposed_token_retains_its_complete_original_range():
    prefix = " ".join(f"term{i}" for i in range(256)) + " "
    text = prefix + "cafe\u0301"
    query = build_query(
        (QueryContribution(kind="literal", source="task", text=text, source_start=7),)
    )
    assert "café" not in query.terms
    assert [(item.start, item.end) for item in query.exclusions] == [
        (7 + len(prefix), 7 + len(text))
    ]
    assert (
        text[query.exclusions[0].start - 7 : query.exclusions[0].end - 7]
        == "cafe\u0301"
    )


def test_query_bounds_normalization_of_halfwidth_voicing_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normalize = unicodedata.normalize
    examined = 0

    def counted_normalize(form, text):
        nonlocal examined
        examined += len(text)
        assert examined <= 4 * MAX_QUERY_CHARS
        return normalize(form, text)

    text = "\uff76" + "\uff9e" * (MAX_QUERY_CHARS - 1)
    with monkeypatch.context() as patch:
        patch.setattr(unicodedata, "normalize", counted_normalize)
        query = build_query((contribution("literal", "task", text),))

    assert query.terms == ("ガ",)
    assert query.text == text
