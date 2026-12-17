"""Preserve live link, rendering, literal and parsing resource contracts."""

import hashlib
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest
from markdown_it import MarkdownIt

from crewplane.core.memory import check_requests
from crewplane.core.memory import sections as memory_sections
from crewplane.core.memory.generated_evidence import (
    LESSON_END,
    LESSON_START,
)
from crewplane.core.memory.heading_tokens import procedure_tree, visible_heading
from crewplane.core.memory.heading_tree import Heading
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.markdown import (
    SectionBudgetExceeded,
    map_markdown_links,
    parse_markdown,
)
from crewplane.core.memory.markdown_uri import resolve_markdown_uri_path
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import (
    RoleRetrieval,
    fuse_candidates,
    select_sections,
)
from crewplane.core.memory.scoring import TokenOmission
from crewplane.core.memory.section_scope import lesson_spans
from crewplane.core.memory.sections import (
    PreparedMemory,
    SectionBudget,
)
from crewplane.core.memory.sections import (
    section_markdown as parse_sections,
)
from crewplane.core.memory.selection import MemorySelection, render_sections
from tests.experiments.memory.compare_markdown import hybrid_selection
from tests.helpers.hybrid_memory import IDENTITY


def parse_bullet_fixture(path, data, budget=None):
    """Wrap a link fixture in one complete live item, preserving its inner shape."""
    lines = data.splitlines(keepends=True)
    return parse_sections(path, b"- " + b"  ".join(lines), budget)


def delivered_links(markdown):
    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                attributes = dict(attrs)
                self.links.append((attributes.get("href"), attributes.get("title")))

    parser = Links()
    parser.feed(MarkdownIt("commonmark").render(markdown))
    return parser.links


def test_hybrid_comparison_admits_candidates_excluded_by_the_reranker():
    sections = tuple(
        parse_bullet_fixture(
            f"retry-{index}.md", f"## Retry {index}\n\nRetry charge.\n".encode()
        )[0]
        for index in range(21)
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)
    ranks = fuse_candidates(role, ids, ())
    omission = TokenOmission(input_id=ranks[19].section_id, observed_tokens=9000)
    reranked = select_sections(
        role,
        (
            *ranks[:19],
            ranks[19].model_copy(update={"rerank_omission": omission}),
            ranks[20].model_copy(update={"rerank_cap_excluded": True}),
        ),
        tuple(rank.section_id for rank in ranks[:19]),
        "hybrid_reranked",
        IDENTITY,
    )

    hybrid = hybrid_selection(role, reranked)
    assert hybrid.ranks == ranks
    assert len(hybrid.selected) == 5
    assert len(hybrid.budget_exclusions) == 16
    assert all(rank.section_id in hybrid.budget_exclusions for rank in ranks[-2:])


def test_packing_preserves_complete_children_code_tables_and_tries_later_candidates():
    oversized = b"## Queue settings\n\n" + b"Do not change queueDrain. " * 360
    data = (
        b"# Procedures\r\n\r\nOnly on Linux.\r\n\r\n## Queue close\n\n"
        + b"Call queueDrain.\n\n- First step\n- Second step\n\n| case | value |\n| --- | --- |\n| exit | 3 |\n\n```md\n# This is a code example\n```\n"
    )
    sections = (
        *parse_bullet_fixture("settings.md", oversized),
        *parse_bullet_fixture("queue.md", data),
    )
    assert len(sections) == 2
    assert [s.path for s in sections] == ["settings.md", "queue.md"]
    view = PreparedMemory(digest_payload(data.hex()), sections)
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueDrain"),)
    )
    role = RoleRetrieval(view, "work", "executor", query)
    ids = tuple(s.identity for s in sections)
    ranks = fuse_candidates(role, ids, ids)
    result = select_sections(role, ranks, ids, "lexical")
    assert result.budget_exclusions == (ids[0],)
    assert result.selected == (sections[-1],)
    assert "| exit | 3 |" in result.rendered and "Only on Linux." in result.rendered
    assert "# This is a code example" in result.rendered
    assert all(rank.identifier for rank in ranks)
    assert set(ids).issubset(LexicalCorpus(sections).rank(query))


@pytest.mark.parametrize(
    "evidence",
    [
        b"[proof](checks.md).",
        b'<figure style="background-image:url(proof.png)">Proof</figure>',
    ],
)
def test_identical_sections_deduplicate_only_with_matching_scope_and_evidence_targets(
    evidence,
):
    original = b"# API\n\nLinux only.\n\n## Retry\n\nUse 3 attempts. " + evidence
    sources = [
        ("MEMORY.md", original),
        ("duplicate.md", original),
        ("sub/other.md", original),
        ("four.md", original.replace(b"3 attempts", b"4 attempts")),
        ("scope.md", original.replace(b"Linux only", b"FreeBSD only")),
    ]
    sections = tuple(parse_bullet_fixture(name, data)[-1] for name, data in sources)
    view = PreparedMemory("a" * 64, sections)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="retry attempts"),)
    )
    role = RoleRetrieval(view, "work", "executor", query)
    ids = tuple(s.identity for s in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert selection.duplicates == (ids[1],)
    assert {s.path for s in selection.selected} == {
        "MEMORY.md",
        "sub/other.md",
        "four.md",
        "scope.md",
    }


@pytest.mark.parametrize(
    "evidence",
    [
        b'<figure style="background:url(proof.png)">Proof</figure>',
        b'<img src="proof.png" style="background:url(proof.png)">',
        rb'<img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">',
        (
            rb'<img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">'
            b" and [runbook](/guide)"
        ),
        rb'[<img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">](/guide)',
    ],
)
def test_rebased_css_targets_deduplicate_during_recall(evidence):
    original = b"## Retry\n\nSee " + evidence + b"."
    sections = (
        parse_bullet_fixture("MEMORY.md", original)[0],
        parse_bullet_fixture(
            "topics/queue.md", original.replace(b"proof.png", b"../proof.png")
        )[0],
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry proof"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert selection.selected == sections[:1]
    assert selection.duplicates == ids[1:]


@pytest.mark.parametrize(
    "markup",
    [
        r"See [run\]book](guide).",
        r"See ![run\]book](guide).",
        r"See [runbook](guide\.).",
    ],
)
def test_markdown_link_mapping_still_rejects_escapes_in_link_syntax(markup):
    with pytest.raises(ValueError, match="inline link destination"):
        map_markdown_links(
            markup, lambda prefix, target: prefix.replace(target, "/new")
        )


def test_markdown_link_mapping_preserves_callbacks_before_later_rejection():
    document = (
        '[first](a.md "Keep this title") <span style="background:url(icon.png)"></span>\r\n'
        '\r\n[second](b.md "Untouched") [unresolved]\r\n\r\n[anchor]: fixed.md\r\n'
    )
    calls = []
    structure = []

    def unchanged_reference(target):
        calls.append(("reference", target))
        return True

    def check_css(target):
        calls.append(("css", target))

    def replace(prefix, target):
        calls.append(("link", prefix, target))
        return prefix

    with pytest.raises(ValueError, match="A possible reference depends on its source"):
        map_markdown_links(
            document,
            replace,
            reject_unresolved_references=True,
            reference_unchanged=unchanged_reference,
            check_css=check_css,
            block_structure=structure,
        )

    assert calls == [
        ("reference", "fixed.md"),
        ("css", "icon.png"),
        ("link", "](a.md", "a.md"),
    ]
    assert [block[0] for block in structure] == [
        "paragraph_open",
        "inline",
        "paragraph_close",
        "paragraph_open",
        "inline",
    ]


@pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
def test_markdown_link_mapping_preserves_line_endings_and_titles(line_ending):
    document = line_ending.join(
        ('[first](a.md "Keep this title")', "", "[second](b.md 'Untouched')", "")
    )

    mapped = map_markdown_links(
        document, lambda prefix, target: prefix.replace(target, f"./{target}")
    )

    assert mapped == document.replace("](a.md", "](./a.md").replace(
        "](b.md", "](./b.md"
    )


def test_bullet_materialization_keeps_authored_references_and_rebased_delivery():
    data = (
        b"\r\n- Restart only after reading [Z][z] and [A][a].\r\n\r\n"
        b"- Record the lease.\r\n\r\n"
        b"[a]: guides/first.md\r\n[z]: guides/last.md\r\n"
        b"[unused]: unrelated.md\r\n"
    )

    restart, notes = parse_sections("topics/ops.md", data)

    assert (restart.line, restart.end_line, notes.line) == (2, 2, 4)
    assert restart.source_hash == notes.source_hash == hashlib.sha256(data).hexdigest()
    assert restart.markdown == "- Restart only after reading [Z][z] and [A][a]."
    assert restart.references == "[A]: <guides/first.md>\n[Z]: <guides/last.md>"
    assert not notes.references
    assert delivered_links(restart.delivery or restart.content) == [
        ("topics/guides/last.md", None),
        ("topics/guides/first.md", None),
    ]


def test_bullet_materialization_charges_authored_item_before_delivery(monkeypatch):
    path = "topics/ops.md"
    authored = "- Restart after reading [Guide](guide.md)."
    data = (authored + "\r\n").encode()
    authored_cost = 256 + len(path.encode()) + len(authored.encode())
    budget = SectionBudget(authored_cost)
    limits = []
    render = memory_sections.inline_evidence_links

    def observe_render(path, text, references, remaining, destination=""):
        limits.append(remaining)
        return render(path, text, references, remaining, destination)

    monkeypatch.setattr(memory_sections, "inline_evidence_links", observe_render)

    with pytest.raises(SectionBudgetExceeded, match="preparation budget"):
        parse_sections(path, data, budget)
    assert budget.remaining == 0
    assert limits == [0]

    delivery = "- Restart after reading [Guide](<topics/guide.md>)."
    sufficient = SectionBudget(authored_cost + len(delivery.encode()))
    (section,) = parse_sections(path, data, sufficient)
    assert section.delivery == delivery
    assert sufficient.remaining == 0
    assert limits == [0, len(delivery.encode())]


@pytest.mark.parametrize(
    "title",
    [
        '"Operations"',
        "'Operations'",
        "(Operations)",
        '"Queue\noperations"',
        r'"Queue \"operations\""',
    ],
)
@pytest.mark.parametrize("target", ["/ops", "/ops/Restart_(Linux)"])
@pytest.mark.parametrize("padding", ["", " ", "\n "], ids=["none", "space", "newline"])
def test_titled_links_deduplicate_across_files_and_preserve_distinct_titles(
    title, target, padding
):
    original = f"## Restart\n\nSee the [runbook]({padding}{target} {title}).\n"
    sections = tuple(
        parse_bullet_fixture(path, text.encode())[0]
        for path, text in (
            ("one.md", original),
            ("topics/two.md", original),
            ("topics/three.md", original.replace(target, target + "-v2")),
            ("topics/four.md", original.replace(title, '"Other operations"')),
        )
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="restart runbook"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert selection.selected == (sections[0], *sections[2:])
    assert selection.duplicates == (ids[1],)


def test_escaped_link_examples_stay_distinct_in_recall():
    original = (
        rb"## Retry"
        + b"\n\n"
        + rb'Print \[sample](a|b) and see [guide](a%7Cb "proof").'
    )
    sections = (
        parse_bullet_fixture("one.md", original)[0],
        parse_bullet_fixture("two.md", original.replace(b"a|b", b"a%7Cb"))[0],
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert selection.selected == sections
    assert not selection.duplicates


def test_frozen_selection_reopens_when_css_meanings_now_deduplicate():
    text = (
        b"## Retry\n\nSee "
        rb'<img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">'
        b" and [runbook](/guide)."
    )
    sections = (
        parse_bullet_fixture("MEMORY.md", text)[0],
        parse_bullet_fixture(
            "topics/queue.md", text.replace(b"proof.png", b"../proof.png")
        )[0],
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry proof"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)
    current = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert current.selected == sections[:1]

    historical = current.model_copy(
        update={
            "selected": sections,
            "rendered": render_sections(sections),
            "duplicates": (),
        }
    )
    reopened = MemorySelection.model_validate_json(historical.model_dump_json())

    assert reopened.selected == sections
    assert reopened.rendered == historical.rendered


@pytest.mark.parametrize("attribute", ["href", 'href=""'])
def test_frozen_self_links_preserve_their_filename(attribute):
    data = f"## Retry\n\nSee <a {attribute}>this runbook</a> for retries."
    paths = ("MEMORY.md", "queue.md", "topics/queue.md")
    sections = tuple(parse_bullet_fixture(path, data.encode())[0] for path in paths)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="retry runbook"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert {section.path for section in selection.selected} == set(paths)
    for path in paths:
        assert f'<a href="{path}">this runbook</a>' in selection.rendered


def test_line_ending_copies_share_one_recall_slot():
    lesson = b"## Retention\n\nKeep junipercache entries for two days."
    crlf = lesson.replace(b"\n", b"\r\n")
    sources = [
        ("retention-a.md", crlf),
        ("retention-b.md", lesson),
        ("snapshots.md", b"## Snapshots\n\nRotate junipercache snapshots weekly."),
    ]
    sections = tuple(parse_bullet_fixture(name, data)[0] for name, data in sources)
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="junipercache"),)
    )
    role = RoleRetrieval(
        PreparedMemory("a" * 64, sections), "work", "executor", query, max_records=2
    )
    ids = tuple(section.identity for section in sections)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert result.selected == (sections[0], sections[2])
    assert result.duplicates == (sections[1].identity,)
    authored = b"- " + b"  ".join(crlf.splitlines(keepends=True))
    assert result.selected[0].markdown.encode() == authored
    assert result.selected[0].source_hash == hashlib.sha256(authored).hexdigest()


def test_visible_heading_preserves_text_and_normalizes_inline_breaks():
    blocks = MarkdownIt("commonmark", {"html": True}).parse(
        "Verify *the* `queue`\nnow  \nagain<BR />today<!-- hidden -->."
    )
    (inline,) = (token for token in blocks if token.type == "inline")

    assert visible_heading(inline) == "Verify the queue now again today."


@pytest.mark.parametrize(
    ("raw_title", "normalized", "instruction"),
    [
        ("**Step 2** (of 4)", "step 2 (of 4)", False),
        ("**Step 2** (of 4): do `work`", "step 2 (of 4): do work", True),
    ],
)
def test_heading_keeps_raw_title_and_classifies_visible_step_text(
    raw_title, normalized, instruction
):
    blocks = MarkdownIt("commonmark").parse(f"# {raw_title}\n")
    (inline,) = (token for token in blocks if token.type == "inline")

    heading = Heading.from_inline(1, 1, inline, visible_heading(inline), False)

    assert heading.title == raw_title
    assert heading.normalized_title == normalized
    assert heading.step == "2"
    assert heading.has_step_instruction is instruction


def test_named_step_exceptions_keep_sibling_ownership_and_source_order():
    document = (
        "## Restart procedure\n\n"
        "### Step 2: First\n\nRecord the lease.\n\n"
        "### Exceptions for Step 2\n\nNever restart production.\n\n"
        "### Step 4: Another\n\nValidate the queue.\n\n"
        "#### Step 2: Nested\n\nInspect current ownership.\n\n"
        "### Exceptions for Step 2\n\nDo not skip the second audit.\n"
    )
    blocks = MarkdownIt("commonmark").parse(document)

    _, tree, _ = procedure_tree(blocks, document.splitlines(keepends=True), [], None)

    assert tree.step_qualifications == {2: (6, 18)}


def test_procedure_tree_orders_managed_and_authored_requests_by_source_line():
    document = (
        "## Step 1\n\nRun Check 1 below.\n\n"
        f"{LESSON_START}\n\n### Step 2\n\nRun Check 2 below.\n\n{LESSON_END}\n\n"
        "## Step 3\n\nRun Check 3 below."
    )
    blocks = MarkdownIt("commonmark", {"html": True}).parse(document)

    headings, tree, required = procedure_tree(
        blocks, document.splitlines(keepends=True), list(lesson_spans(blocks)), None
    )

    assert tuple(headings) == (0, 12)
    assert tree.required_ends == {12: None}
    assert required == [(0, None), (6, None), (12, None)]


def test_dense_check_names_without_a_forward_request_skip_numbered_scanning(
    monkeypatch,
):
    class NoNumberedScan:
        def finditer(self, prose):
            pytest.fail(f"Scanned {len(prose)} characters without a forward request.")

    monkeypatch.setattr(check_requests, "_NUMBERED_CHECKS", NoNumberedScan())
    names = ", ".join(f"Check {number}" for number in range(1, 20_001))

    assert check_requests.following_check_reference(names, 0) is None


def test_multiline_link_mapping_stays_inside_each_list_item():
    sections = tuple(
        parse_bullet_fixture(
            path,
            b'## Retry\n\n- [a](\n  /ops "Ops") followed by literal ](\n- [b](/next)\n',
        )[0]
        for path in ("one/retry.md", "two/retry.md")
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert result.selected == sections[:1]
    assert result.duplicates == ids[1:]
    assert (
        'href="/ops" title="Ops"' in result.rendered or '/ops "Ops"' in result.rendered
    )
    assert "followed by literal ](" in result.rendered
    assert "/next" in result.rendered


def test_unfinished_parenthesized_check_enumeration_stays_bounded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from crewplane.core.memory.sections import section_markdown\n"
            "data = ('- Call queueRestart after the following checks (Check 1'"
            " + ', then Check 2' * 1200 + '\\n\\n  ## Check 1\\n\\n  Verify the lease.').encode()\n"
            "sections = section_markdown('runbook.md', data)\n"
            "assert not sections[0].checks_complete",
        ],
        check=True,
        timeout=5,
    )


def test_conflicting_evidence_labels_resolve_per_source_within_frozen_budget():
    sections = tuple(
        section
        for path, reference, destination, title in (
            (
                "start.md",
                "[proof][run-log]",
                "start.log?view=full#pass",
                "Start receipt",
            ),
            ("stop.md", "[run-log][]", "stop.log?view=full#pass", "Stop receipt"),
        )
        for section in parse_bullet_fixture(
            path,
            (
                f"# Queue {path}\n\nCall queueRestart. See {reference}.\n\n"
                f'# References\n\n[run-log]: <{destination}> "{title}"\n'
            ).encode(),
        )
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    ranks = fuse_candidates(role, ids, ())
    result = select_sections(role, ranks, ids, "lexical")

    assert len(result.selected) == 2
    assert set(delivered_links(result.rendered)) == {
        ("start.log?view=full#pass", "Start receipt"),
        ("stop.log?view=full#pass", "Stop receipt"),
    }
    constrained = replace(role, max_chars=len(result.rendered) - 1)
    packed = select_sections(constrained, ranks, ids, "lexical")
    assert len(packed.selected) == len(packed.budget_exclusions) == 1
    assert len(packed.rendered) <= constrained.max_chars


def test_rendered_evidence_declares_the_base_of_nested_source_links():
    sections = parse_bullet_fixture(
        "notes/policy.md", b"## Batch retry\n\nOpen [the checklist](../checklist.md)."
    )
    rendered = render_sections(sections)
    assert "Source: .crewplane/memory/notes/policy.md:1" in rendered
    assert "[the checklist](<checklist.md>)" in rendered
    assert "Relative links are rebased to `.crewplane/memory/`." in rendered


def test_frozen_reference_definition_preserves_the_ordered_list():
    (section,) = parse_bullet_fixture(
        "queue.md",
        b"# Queue restart\n\n1. [proof]: run.log\n\n"
        b"   Verify [proof].\n2. Restart the queue.\n",
    )

    class Tags(HTMLParser):
        elements: list[tuple[str, dict[str, str | None]]]

        def __init__(self):
            super().__init__()
            self.elements = []

        def handle_starttag(self, tag, attrs):
            self.elements.append((tag, dict(attrs)))

    tags = Tags()
    tags.feed(MarkdownIt("commonmark").render(section.delivery or section.content))
    assert [tag for tag, _ in tags.elements if tag in {"ol", "li", "a"}] == [
        "li",
        "ol",
        "li",
        "a",
        "li",
    ]
    assert ("a", {"href": "run.log"}) in tags.elements


@pytest.mark.parametrize(
    ("definition", "continuation"),
    [(b"[proof]: ", b""), (b"1. [proof]: ", b"   ")],
    ids=["inline-markdown", "structural-fallback"],
)
def test_reference_expansion_stops_at_the_remaining_section_budget(
    definition, continuation
):
    data = (
        b"# Queue restart\n\n"
        + definition
        + b"https://example.invalid/"
        + b"x" * 16384
        + b"\n\n"
        + continuation
        + b"Verify "
        + b"[proof] " * 400
        + b".\n"
    )
    tracemalloc.start()
    try:
        with pytest.raises(SectionBudgetExceeded, match="32 MiB preparation budget"):
            parse_bullet_fixture("queue.md", data, SectionBudget(131072))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3 * 1024**2


def test_html_fallback_checks_escaped_fence_size_before_rendering():
    data = (
        b"# Queue restart\n\n1. [proof]: run.log\n\n   Verify [proof].\n\n"
        b"```text\n" + b'"' * (512 * 1024) + b"\n```\n"
    )
    tracemalloc.start()
    try:
        with pytest.raises(SectionBudgetExceeded, match="32 MiB preparation budget"):
            parse_bullet_fixture("queue.md", data, SectionBudget(768 * 1024))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 6 * 1024**2


def test_frozen_reference_keeps_first_definition_and_does_not_bind_peer_prose():
    (referenced, *_) = parse_bullet_fixture(
        "refs.md",
        b"[proof]: original.log\n\n# Queue restart\n\n"
        b"> Call queueRestart. See [proof].\n\n[proof]: ignored.log\n",
    )
    (peer,) = parse_bullet_fixture(
        "peer.md",
        b"# Queue status\n\nFor queueRestart, keep the literal [proof].\n",
    )
    rendered = render_sections((referenced, peer))
    assert "keep the literal [proof]" in rendered
    assert delivered_links(rendered) == [("original.log", None)]
    assert "ignored.log" not in rendered


def test_separator_dense_inline_target_stops_within_the_section_budget():
    data = (
        b"# Evidence\n\nSee [proof](logs/"
        + b"/" * (3 * 1024**2)
        + b"%2E%2e/run.log).\n"
    )
    tracemalloc.start()
    try:
        with pytest.raises(SectionBudgetExceeded, match="32 MiB preparation budget"):
            parse_bullet_fixture(
                "queue/retry.md", data, SectionBudget(len(data) + 1024)
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 40 * 1024**2


@pytest.fixture
def dense_relative_markdown_links():
    path = ("p" * 99 + "/") * 32 + "retry.md"
    data = b"# Queue restart\n\n" + b"".join(
        f"[log](checks/{index}.log)\n".encode() for index in range(8_000)
    )
    return path, data


def test_distinct_relative_targets_stop_within_the_section_budget(
    dense_relative_markdown_links,
):
    path, data = dense_relative_markdown_links
    tracemalloc.start()
    try:
        with pytest.raises(SectionBudgetExceeded, match="32 MiB preparation budget"):
            parse_bullet_fixture(
                path, data, SectionBudget(len(data) + len(path) + 1024)
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 36 * 1024**2


def test_meaning_of_many_markdown_links_with_long_paths_stays_bounded(
    dense_relative_markdown_links,
):
    path, data = dense_relative_markdown_links
    (section,) = parse_bullet_fixture(path, data)

    tracemalloc.start()
    try:
        meaning = section.meaning
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert meaning != section.model_copy(update={"path": "retry.md"}).meaning
    assert peak < 16 * 1024**2


@pytest.mark.parametrize(
    "body", [b'<a href="./log">log</a>', b"log"], ids=["anchor", "plain"]
)
@pytest.mark.parametrize("prefix", [b"", b"Use "], ids=["block", "inline"])
@pytest.mark.parametrize("tag", [b"div", b"span"])
def test_attribute_dense_html_stops_before_allocating_html_attributes(
    body, prefix, tag
):
    data = (
        b"# Queue restart\n\n"
        + prefix
        + b"<"
        + tag
        + b" x" * 400_000
        + b">"
        + body
        + b"</"
        + tag
        + b">\n"
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queue restart"),)
    )
    tracemalloc.start()
    try:
        with pytest.raises(SectionBudgetExceeded, match="HTML.*attribute limit"):
            sections = parse_bullet_fixture(
                "queue/retry.md", data, SectionBudget(len(data) + 1024)
            )
            role = RoleRetrieval(
                PreparedMemory("a" * 64, sections), "work", "executor", query
            )
            ids = LexicalCorpus(sections).rank(query)
            select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 12 * 1024**2


@pytest.mark.parametrize(("tag", "separator"), [("div", ""), ("span", "\n")])
def test_attribute_limit_preserves_literal_inline_code(tag, separator):
    literal_tag = f"<{tag}" + " x" * 4_097 + ">"
    (section,) = parse_bullet_fixture(
        "queue/retry.md", f"## Example\n\nUse `{separator}{literal_tag}`.\n".encode()
    )
    assert literal_tag in section.markdown


@pytest.mark.parametrize("structural_fallback", [False, True])
def test_linked_multiline_code_with_attribute_dense_literal_is_bounded(
    structural_fallback,
):
    literal_tag = "<span" + " x" * 400_000 + ">"
    text = f"## Example\n\nUse `\n{literal_tag}`. See [logs](./run.log).\n"
    if structural_fallback:
        text += (
            "\n1. First item.\n\n   [local]: ./checks.md\n\n2. See [checks][local].\n"
        )
    tracemalloc.start()
    try:
        (section,) = parse_bullet_fixture("queue/retry.md", text.encode())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 12 * 1024**2
    assert section.delivery is not None
    assert "queue/run.log" in section.delivery
    if structural_fallback:
        assert "<ol>" in section.delivery
        assert "queue/checks.md" in section.delivery
        assert "&lt;span" in section.delivery
    else:
        assert literal_tag in section.delivery


def test_meaning_of_many_css_urls_with_long_relative_paths_stays_bounded():
    style = ", ".join(f"url(proof-{index}.png)" for index in range(8_000))
    data = f'## Retry\n\nSee <figure style="background-image:{style}">Proof</figure>.'
    folder = "/".join(["d" * 199] * 16)
    (section,) = parse_bullet_fixture(f"{folder}/retry.md", data.encode())

    tracemalloc.start()
    try:
        meaning = section.meaning
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert meaning != section.model_copy(update={"path": "retry.md"}).meaning
    assert peak < 12 * 1024**2


def test_authored_html_alone_resolves_relative_links():
    (section,) = parse_bullet_fixture(
        "one/retry.md",
        b'## Retry\n\nUse <a href="./checks.md">the checks</a> '
        b'or <a href="https://example.com/checks.md">the external checks</a>.\n',
    )
    assert '<a href="one/checks.md">the checks</a>' in render_sections((section,))
    assert '<a href="https://example.com/checks.md">' in render_sections((section,))


@pytest.mark.parametrize("style", ["linked", "standalone", "html-fallback"])
def test_authored_html_image_resolves_relative_to_the_source(style):
    image = '<IMG alt="latency plot" src="plots/run.png?view=full#latency" />'
    if style == "linked":
        image = '<a href="plots/run.png?view=full#latency">' + image + "</a>"
    elif style == "html-fallback":
        image += "\n\n1. [checks]: checks.md\n\n2. See [checks]."
    (section,) = parse_bullet_fixture(
        "topics/queues.md", f"## Evidence\n\n{image}".encode()
    )

    delivery = render_sections((section,))

    assert 'src="topics/plots/run.png?view=full#latency"' in delivery
    if style == "linked":
        assert 'href="topics/plots/run.png?view=full#latency"' in delivery
    elif style == "html-fallback":
        assert "<ol>" in delivery


@pytest.mark.parametrize("layout", ["inline", "block", "html-fallback"])
@pytest.mark.parametrize("with_image_set", [False, True])
def test_frozen_css_and_image_src_identify_the_same_image(layout, with_image_set):
    target = "proof.png?x=1&amp;y=2#image"
    image_set = (
        "--retina:image-set('/retina.png;a' 2x, url(opaque.png) 3x); "
        "border-image:url(frame.png); "
        if with_image_set
        else ""
    )
    image = (
        f'<img src="{target}" style="background-image:url({target}); '
        f"{image_set}"
        """mask-image:url('/mask.svg'); --literal:'url(literal.png)'; """
        '/* url(comment.png) */ color:red">'
    )
    text = f"## Verification\n\n{image}\n"
    if layout == "inline":
        text = text.replace("<img", "Inspect <img")
    elif layout == "html-fallback":
        text += "\n1. [checks]: checks.md\n\n2. See [checks]."
    (section,) = parse_bullet_fixture("topics/queue.md", text.encode())

    delivery = render_sections((section,))

    assert f'src="topics/{target}"' in delivery
    assert f"url(&quot;topics/{target}&quot;)" in delivery
    assert "url('/mask.svg')" in delivery
    assert "'url(literal.png)'" in delivery
    assert "/* url(comment.png) */" in delivery
    if with_image_set:
        assert "--retina:image-set('/retina.png;a' 2x, url(opaque.png) 3x)" in delivery
        assert "border-image:url(&quot;topics/frame.png&quot;)" in delivery
    if layout == "html-fallback":
        assert "<ol>" in delivery


@pytest.mark.parametrize("structural_fallback", [False, True])
def test_frozen_media_source_resolves_relative_to_its_document(structural_fallback):
    text = (
        '## Verification\n\nWatch <video><source src="runs/proof.webm?x=1&amp;y=2#t=2">'
        '<source src="/archive/proof.webm"></video>.\n'
    )
    if structural_fallback:
        text += "\n1. [checks]: checks.md\n\n2. See [checks]."
    (section,) = parse_bullet_fixture("topics/queue.md", text.encode())

    delivery = render_sections((section,))

    assert 'src="topics/runs/proof.webm?x=1&amp;y=2#t=2"' in delivery
    assert 'src="/archive/proof.webm"' in delivery
    if structural_fallback:
        assert "<ol>" in delivery


@pytest.mark.parametrize("structural_fallback", [False, True])
def test_frozen_video_resolves_its_source_and_poster(structural_fallback):
    text = (
        "## Incident recording\n\n"
        '<video controls src="clips/incident.mp4" poster="clips/poster.png"></video>\n'
    )
    if structural_fallback:
        text += "\n1. [checks]: checks.md\n\n2. See [checks]."
    (section,) = parse_bullet_fixture("remote/recordings.md", text.encode())

    delivery = render_sections((section,))

    assert 'src="remote/clips/incident.mp4"' in delivery
    assert 'poster="remote/clips/poster.png"' in delivery


@pytest.mark.parametrize("structural_fallback", [False, True])
def test_frozen_responsive_images_resolve_every_candidate(structural_fallback):
    text = (
        "## Verification\n\n<picture>\n"
        '<source srcset="data:image/png;base64,AAAA 1x, ./plots/run.png?x=1&amp;y=2#chart 2x">\n'
        '<img src="/fallback.png" srcset="small.png, large.png 640w, /external.png 800w">\n'
        "</picture>\n"
    )
    if structural_fallback:
        text += "\n1. [checks]: checks.md\n\n2. See [checks]."
    (section,) = parse_bullet_fixture("topics/queue.md", text.encode())

    delivery = render_sections((section,))

    assert 'src="/fallback.png"' in delivery
    assert (
        'srcset="data:image/png;base64,AAAA 1x, topics/plots/run.png?x=1&amp;y=2#chart 2x"'
        in delivery
    )
    assert (
        'srcset="topics/small.png, topics/large.png 640w, /external.png 800w"'
        in delivery
    )
    if structural_fallback:
        assert "<ol>" in delivery


@pytest.mark.parametrize("nested_definition", [False, True])
def test_inline_reference_and_html_evidence_resolve_to_the_same_source_path(
    nested_definition,
):
    definition = (
        b"1. [ref]: checks.md\n\n" if nested_definition else b"[ref]: checks.md\n\n"
    )
    (section,) = parse_bullet_fixture(
        "one/retry.md",
        b"## Retry\n\n"
        + definition
        + b'Follow [first](checks.md "Verification"), [second][ref], and '
        b'<A title="literal href=ignored" href=checks.md>third</A>.\n\n'
        b"<div>\n<a href='checks.md?x=1&amp;y=2#log'>fourth</a>\n</div>\n\n"
        b'<a href=" https://example.org/checks ">external checks</a> and '
        b'<a href=" &#9;./other.md?x=1#log ">other local checks</a>.\n\n'
        b'```html\n<a href="checks.md">literal example</a>\n```\n',
    )

    class Links(HTMLParser):
        targets: list[dict[str, str | None]]

        def __init__(self):
            super().__init__()
            self.targets = []

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.targets.append(dict(attrs))

    links = Links()
    links.feed(MarkdownIt("commonmark").render(render_sections((section,))))
    assert links.targets == [
        {"href": "one/checks.md", "title": "Verification"},
        {"href": "one/checks.md"},
        {"href": "one/checks.md", "title": "literal href=ignored"},
        {"href": "one/checks.md?x=1&y=2#log"},
        {"href": "https://example.org/checks"},
        {"href": "one/other.md?x=1#log"},
    ]
    assert "&lt;a href=&quot;checks.md&quot;&gt;literal example&lt;/a&gt;" in (
        MarkdownIt("commonmark").render(render_sections((section,)))
    )


def test_frozen_evidence_reference_survives_sectioning_and_counts_toward_budget():
    sections = parse_bullet_fixture(
        "runbooks.md",
        b"# Queue retry\n\nUse queueRestart. See [proof][run-log].\n\n"
        b"# References\n\n[run-log]:\n  <checks/run%20log.md?view=full#result>\n"
        b'  "Test receipt"\n[unused]: unrelated.md\n',
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    (key,) = LexicalCorpus(sections).rank(query)
    ranks = fuse_candidates(role, (key,), ())
    result = select_sections(role, ranks, (key,), "lexical")
    assert "unrelated.md" not in result.rendered
    assert delivered_links(result.rendered) == [
        ("checks/run%20log.md?view=full#result", "Test receipt")
    ]
    constrained = replace(role, max_chars=len(result.rendered) - 1)
    excluded = select_sections(constrained, ranks, (key,), "lexical")
    assert excluded.rendered == ""
    assert excluded.budget_exclusions == (key,)


def test_deduplication_ignores_bracketed_code_and_distinguishes_link_uri_components():
    lesson = (
        b"## Retry\n\nUse `items[0]` and [proof](run.md%23notes).\n\n"
        b"```md\n[example]: literal.md\n```\n"
    )
    sections = (
        *parse_bullet_fixture("one.md", lesson),
        *parse_bullet_fixture("two.md", lesson),
        *parse_bullet_fixture("three.md", lesson.replace(b"%23", b"#")),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(s.identity for s in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert selection.duplicates == (ids[1],)
    assert {section.path for section in selection.selected} == {"one.md", "three.md"}


@pytest.mark.parametrize(
    "data",
    [
        b"## Retry\n\nFollow [proof][ref].\n\n[ref]: checks.md\n",
        b'## Retry\n\nFollow <a href="checks.md">proof</a>.\n',
        b'## Retry\n\nCheck <img srcset="checks.png 320w">.\n',
        b'## Retry\n\nCheck <svg><use xlink:href="checks.svg#retry"></use></svg>.\n',
        b'## Retry\n\n<object data="checks.pdf"></object>\n',
        b'## Retry\n\nCheck <video poster="checks.png"></video>.\n',
        b'## Retry\n\n<blockquote cite="checks.md">Retry proof</blockquote>\n',
        b'## Retry\n\n<form method="post"><button>Open proof</button></form>\n',
        b'## Retry\n\n<form action="checks.html"><button>Open checks</button></form>\n',
        b'## Retry\n\n<form action="/default"><button formaction="checks.html">Open</button></form>\n',
        b'## Retry\n\n<form action="/default"><input type="submit" formaction="checks.html"></form>\n',
    ],
)
def test_identical_document_relative_links_in_different_directories_are_kept(data):
    sections = tuple(
        parse_bullet_fixture(path, data)[0] for path in ("one/retry.md", "two/retry.md")
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry proof"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert selection.selected == sections
    assert not selection.duplicates
    if b"[ref]:" in data:
        assert delivered_links(selection.rendered) == [
            ("one/checks.md", None),
            ("two/checks.md", None),
        ]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (b"log%FF.txt", b"log%EF%BF%BD.txt"),
        (b"logs%2F2026.txt", b"logs/2026.txt"),
        (b"checks/", b"checks"),
        (b"checks//log", b"checks/log"),
        (b"a&amp;b.md", b"a%26b.md"),
        (b"viewer.html#id=A%26tab=B", b"viewer.html#id=A&tab=B"),
    ],
)
def test_distinct_evidence_targets_prevent_deduplication(first, second):
    if first in {b"checks//log", b"a&amp;b.md"}:
        expected = (first.replace(b"&amp;", b"&").decode(), second.decode())
        paths = []
        for target in (first, second):
            _, inline, _ = parse_markdown(f"[proof]({target.decode()})")
            href = (inline.children or [])[0].attrGet("href")
            paths.append(resolve_markdown_uri_path("one.md", urlsplit(href).path))
        assert tuple(paths) == expected

    sections = tuple(
        parse_bullet_fixture(path, b"## Retry\n\nRead [proof](" + target + b").\n")[0]
        for path, target in zip(("one.md", "two.md"), (first, second), strict=True)
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry proof"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert selection.selected == sections
    assert not selection.duplicates


@pytest.mark.parametrize(
    "html",
    [
        '<a href="https://example.org/checks">proof</a>',
        '<div><img src="/checks.png"></div>',
    ],
)
def test_absolute_html_links_deduplicate_across_directories(html):
    data = f"## Retry\n\n{html}\n".encode()
    sections = tuple(
        parse_bullet_fixture(path, data)[0] for path in ("one/retry.md", "two/retry.md")
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(s.identity for s in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert selection.selected == sections[:1]
    assert selection.duplicates == ids[1:]
