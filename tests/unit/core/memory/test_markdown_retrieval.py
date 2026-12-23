"""The live memory grammar is a complete, source-accurate top-level item."""

import hashlib

import pytest

from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.markdown import SectionBudgetExceeded, markdown_lines
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import RoleRetrieval, select_lexical_sections
from crewplane.core.memory.sections import (
    PreparedMemory,
    SectionBudget,
    section_markdown,
)
from crewplane.core.memory.selection import MemorySelection, render_sections
from tests.helpers.memory import LIST_ITEM_PREFIXES

EXAMPLE = (
    "- When the Codex extractor fails, preserve its exit code and redact credentials before reporting diagnostics.\n"
    "  Check scalar authorization headers such as `mcp_servers.<server>.http_headers.Authorization` separately.\n"
    "  Suppress diagnostics when credential values in headers, inline TOML tables, or arrays cannot be identified reliably.\n"
    "- When recovering a partial save or checking for duplicates after a move, verify the lesson digest and resolve\n"
    "  each relative link from both file locations before confirming that its target is the same.\n"
    "- On a partial-save retry with writes pending, keep confirmed locations tied to the baseline and journal that\n"
    "  verified them until the replacement journal is installed. If a concurrent edit stops the retry earlier,\n"
    "  retain the locations that still verify against the original journal.\n"
    "- If a missing destination parent or a permission error proves a memory write never started, report `unsaved`.\n"
    "  Use `save_unconfirmed` when the write may have started and readback cannot establish the outcome.\n"
    "- Automatically replace a memory rule only when one contiguous, verbatim passage in the retained source\n"
    "  explicitly authorizes changing that rule for the same scope.\n"
)


def select(data, query, **limits):
    sections = section_markdown("MEMORY.md", data.encode())
    request = build_query(
        (QueryContribution(kind="literal", source="test", text=query),)
    )
    role = RoleRetrieval(
        PreparedMemory("a" * 64, sections), "work", "executor", request, **limits
    )
    return select_lexical_sections(role, LexicalCorpus(sections).rank(request))


def test_sections_wildcard_exports():
    exports = {}
    exec("from crewplane.core.memory.sections import *", {}, exports)

    assert set(exports) == {
        "LESSON_END",
        "LESSON_START",
        "MarkdownSection",
        "PreparedMemory",
        "SectionBudget",
        "bullet_checks_complete",
        "cache",
        "digest_payload",
        "has_forward_reference",
        "has_inline_evidence",
        "hashlib",
        "inline_evidence_links",
        "parse_markdown",
        "section_markdown",
    }


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("title", ["", "# Project memory\n\n"])
def test_five_complete_bullets_have_exact_source_ranges(ending, title):
    data = (title + EXAMPLE).replace("\n", ending).encode()
    sections = section_markdown("MEMORY.md", data)
    assert len(sections) == 5
    for section in sections:
        assert section.headings == () and section.scope == ""
        assert section.source_hash == hashlib.sha256(data).hexdigest()
        assert (
            "".join(
                markdown_lines(data.decode())[section.line - 1 : section.end_line]
            ).rstrip("\r\n")
            == section.markdown
        )
    expected = section_markdown("MEMORY.md", EXAMPLE.encode())
    assert [s.markdown.replace(ending, "\n") for s in sections] == [
        s.markdown for s in expected
    ]
    assert [s.line for s in sections] == [
        s.line + (2 if title else 0) for s in expected
    ]


def test_exact_example_recalls_one_complete_credential_rule():
    selection = select(EXAMPLE, "scalar authorization headers", max_records=1)
    assert len(selection.selected) == 1
    assert selection.selected[0].markdown == EXAMPLE.split("- When recovering")[
        0
    ].rstrip("\n")
    assert "Suppress diagnostics" in selection.rendered
    assert "partial-save retry" not in selection.rendered
    assert not select(EXAMPLE, "banana space telescope").selected
    assert select(EXAMPLE, "save_unconfirmed", max_records=1).selected[0].line == 9


@pytest.mark.parametrize("marker", ["-", "*", "+", "1."])
def test_item_keeps_nested_lists_code_headings_qualifiers_and_blank_paragraphs(marker):
    first = (
        f"{marker} Restart only on Linux after the checks below.\n"
        "   Wrapped exception: never restart during backup.\n\n"
        "   - Check the lease.\n"
        "     - Keep its owner.\n\n"
        "   ~~~markdown\n"
        "   - This is a code example, not a new lesson.\n"
        "   ~~~\n\n"
        "   ### Failure procedure\n"
        "   If it fails, keep the current generation.\n"
    )
    sections = section_markdown("ops.md", (first + "\n- An unrelated peer.\n").encode())
    assert len(sections) == 2
    assert sections[0].markdown == first.rstrip("\n")
    assert sections[1].markdown == "- An unrelated peer."
    assert sections[0].checks_complete


def test_headings_prose_quotes_and_fences_do_not_become_lessons():
    data = (
        "# authToken title\n\nThis old authToken prose is outside the list.\n\n"
        "> - quoted authToken example\n\n"
        "~~~md\n- fenced authToken example\n~~~\n\n"
        "- Verify the lease before restarting.\n"
    )
    (section,) = section_markdown("ops.md", data.encode())
    assert section.markdown == "- Verify the lease before restarting."
    assert not select(data, "authToken").selected


def test_sibling_heading_resets_nested_permission_context_but_keeps_parent():
    parent = b"# Deployment\n\n"
    nested = b"## Linux\n\n### Setup\n\n> > Read [guide].\n\n- Check the lease.\n\n"
    sibling = b"## macOS\n\n- Verify the queue.\n\n"
    data = parent + nested + sibling + b"[guide]: linux.md\n"

    linux, mac = section_markdown("ops.md", data)
    revised, unchanged = section_markdown(
        "ops.md", data.replace(b"linux.md", b"new.md")
    )
    (direct,) = section_markdown("ops.md", parent + sibling)
    (standalone,) = section_markdown("ops.md", sibling)

    assert linux.context_digest != revised.context_digest
    assert mac.context_digest == unchanged.context_digest == direct.context_digest
    assert mac.context_digest != standalone.context_digest


@pytest.mark.parametrize(
    "checks",
    [
        "### Check 1\n\nVerify the lease.\n\n### Check 2\n\nVerify the queue.",
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue.",
    ],
)
def test_complete_forward_checks_stay_in_the_same_item(checks):
    text = "- Run Check 1 and Check 2 below before queueRestart.\n\n"
    text += "".join("  " + line + "\n" for line in checks.split("\n"))
    result = select(text, "queueRestart")
    assert len(result.selected) == 1
    assert "Verify the lease." in result.rendered
    assert "Verify the queue." in result.rendered


@pytest.mark.parametrize(
    "suffix",
    [
        "- Check 2: Verify the queue.\n",
        "  2. **Check 2:**\n",
        "  ~~~text\n  Check 2: Verify the queue.\n",
    ],
)
def test_incomplete_item_cannot_borrow_a_check_or_drop_an_unclosed_fence(suffix):
    text = (
        "- Run Check 1 and Check 2 below before queueRestart.\n\n"
        "  1. Check 1: Verify the lease.\n" + suffix
    )
    assert not select(text, "queueRestart").selected


def test_budget_counts_attribution_and_skips_an_entire_oversized_item():
    text = (
        "- queueDrain only after a lease check.\n  "
        + "This prerequisite applies everywhere. " * 350
        + "\n- queueDrain only after checking the backup.\n"
        "  In production leave the lease intact.\n"
    )
    result = select(text, "queueDrain")
    assert len(result.selected) == len(result.budget_exclusions) == 1
    assert "In production leave the lease intact." in result.rendered
    assert "This prerequisite applies everywhere." not in result.rendered
    assert len(result.rendered) <= 8000
    reopened = MemorySelection.model_validate_json(result.model_dump_json())
    assert reopened == result
    assert not select(text, "queueDrain", max_chars=len(result.rendered) - 1).selected


def test_expansion_safety_never_returns_a_partial_qualification():
    text = "- Verify the lease.\n  " + "Never skip the second check. " * 100
    with pytest.raises(SectionBudgetExceeded, match="preparation budget"):
        section_markdown("ops.md", text.encode(), SectionBudget(700))


def test_many_adjacent_bullets_keep_distinct_original_lines():
    text = "".join(f"- Lesson {number}.\n" for number in range(3000))
    sections = section_markdown("ops.md", text.encode())
    assert len(sections) == 3000
    assert sections[-1].line == sections[-1].end_line == 3000
    assert sections[-1].markdown == "- Lesson 2999."
    assert "\n- Lesson 2999.\n" in render_sections(sections[-1:])


@pytest.mark.parametrize("title", ["", "# Project memory\n\n"])
def test_equal_lexical_scores_keep_source_order_at_the_five_item_cap(title):
    body = "".join(
        f"- For queueTie, retain option {letter}.\n" for letter in "abcdefgh"
    )
    selection = select(title + body, "queueTie", max_records=5)
    assert [s.markdown for s in selection.selected] == body.splitlines()[:5]
    assert [s.line for s in selection.selected] == list(
        range(3 if title else 1, 8 if title else 6)
    )


def test_emphasis_does_not_cost_an_extra_recall_slot():
    result = select(
        "- Use backup_guard to verify staging.\n"
        "- Use backup_guard to verify **staging**.\n"
        "- Check backup_guard permissions on replicas.\n",
        "backup_guard",
        max_records=2,
    )
    assert len(result.duplicates) == 1
    assert len(result.selected) == 2
    assert "replicas" in result.rendered
    assert result.rendered.count("verify") == 1


@pytest.mark.parametrize(("prefix", "indent"), LIST_ITEM_PREFIXES)
def test_equivalent_marker_keeps_an_independent_lesson_in_recall(prefix, indent):
    body = "For queueLease, retain the lease.\n\n- Never reset during backup."
    authored = prefix + body.replace("\n", "\n" + " " * indent)
    canonical = "- " + body.replace("\n", "\n  ")
    independent = "- Log the queueLease owner."
    result = select(
        f"{authored}\n{canonical}\n{independent}\n", "queueLease", max_records=2
    )
    assert len(result.duplicates) == 1
    assert len(result.selected) == 2
    assert independent in result.rendered
    assert result.rendered.count("Never reset during backup.") == 1


@pytest.mark.parametrize("marker", ["-", "*", "+", "1.", "2)", "123456789."])
def test_equivalent_outer_markers_share_one_recall_slot_without_rewriting(marker):
    body = (
        "For queueLease, retain the lease.\n\n"
        "- Never reset it during backup.\n"
        "  - Check the owner.\n\n"
        "Read [proof][run]."
    )
    canonical = "- " + body.replace("\n", "\n  ")
    authored = marker + " " + body.replace("\n", "\n" + " " * (len(marker) + 1))
    combined = authored + "\n" + canonical + "\n\n[run]: checks.md\n"
    first, second = section_markdown("MEMORY.md", combined.encode())
    assert first.meaning == second.meaning
    assert first.identity != second.identity
    assert first.markdown == authored
    result = select(combined, "queueLease")
    assert len(result.selected) == 1 and len(result.duplicates) == 1
    changed = combined.replace("Never reset", "Always reset")
    assert section_markdown("MEMORY.md", changed.encode())[0].meaning != first.meaning
    changed_link = combined.replace("checks.md", "other.md")
    assert (
        section_markdown("MEMORY.md", changed_link.encode())[0].meaning != first.meaning
    )
