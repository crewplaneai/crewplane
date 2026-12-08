import hashlib
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest
from markdown_it import MarkdownIt

from crewplane.core.memory import check_requests, markdown, section_materialization
from crewplane.core.memory.check_matching import CheckReference
from crewplane.core.memory.generated_evidence import (
    EVIDENCE_END,
    LESSON_END,
    LESSON_START,
)
from crewplane.core.memory.heading_tokens import procedure_tree, visible_heading
from crewplane.core.memory.heading_tree import Heading
from crewplane.core.memory.lexical import LexicalCorpus, lexically_relevant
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
    section_markdown,
)
from crewplane.core.memory.selection import MemorySelection, render_sections
from tests.experiments.memory.compare_markdown import hybrid_selection
from tests.helpers.hybrid_memory import IDENTITY


def test_hybrid_comparison_admits_candidates_excluded_by_the_reranker():
    sections = tuple(
        section_markdown(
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
        *section_markdown("settings.md", oversized),
        *section_markdown("queue.md", data),
    )
    assert [s.headings[-1] for s in sections] == [
        "Queue settings",
        "Queue close",
    ]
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
    sections = tuple(section_markdown(name, data)[-1] for name, data in sources)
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
        section_markdown("MEMORY.md", original)[0],
        section_markdown(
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


def test_section_materialization_keeps_authored_references_and_rebased_delivery():
    data = (
        b"\r\n## Restart\r\n\r\nRead [Z][z] and [A][a].\r\n\r\n"
        b"## Link notes\r\n\r\n[a]: guides/first.md\r\n[z]: guides/last.md\r\n"
    )

    restart, notes = section_markdown("topics/ops.md", data)

    assert (restart.line, notes.line) == (2, 6)
    assert restart.source_hash == notes.source_hash == hashlib.sha256(data).hexdigest()
    assert restart.markdown == "## Restart\r\n\r\nRead [Z][z] and [A][a]."
    assert restart.references == "[A]: <guides/first.md>\n[Z]: <guides/last.md>"
    assert restart.delivery == (
        "## Restart\n\nRead [Z](<topics/guides/last.md>) and [A](<topics/guides/first.md>)."
    )


def test_section_materialization_charges_authored_section_before_delivery(monkeypatch):
    path = "topics/ops.md"
    authored = "## Restart\r\n\r\nRead [Guide](guide.md)."
    data = (authored + "\r\n").encode()
    authored_cost = 256 + len(path.encode()) + len(authored.encode()) + len(b"Restart")
    budget = SectionBudget(authored_cost)
    limits = []
    render = section_materialization.inline_evidence_links

    def observe_render(path, text, references, remaining, destination=""):
        limits.append(remaining)
        return render(path, text, references, remaining, destination)

    monkeypatch.setattr(
        section_materialization, "inline_evidence_links", observe_render
    )

    with pytest.raises(SectionBudgetExceeded, match="preparation budget"):
        section_markdown(path, data, budget)
    assert budget.remaining == 0
    assert limits == [0]

    delivery = "## Restart\n\nRead [Guide](<topics/guide.md>)."
    sufficient = SectionBudget(authored_cost + len(delivery.encode()))
    (section,) = section_markdown(path, data, sufficient)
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
        section_markdown(path, text.encode())[0]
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
        section_markdown("one.md", original)[0],
        section_markdown("two.md", original.replace(b"a|b", b"a%7Cb"))[0],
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
        section_markdown("MEMORY.md", text)[0],
        section_markdown(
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
    sections = tuple(section_markdown(path, data.encode())[0] for path in paths)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="retry runbook"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(section.identity for section in sections)

    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert {section.path for section in selection.selected} == set(paths)
    for path in paths:
        assert f'<a href="{path}">this runbook</a>' in selection.rendered


@pytest.mark.parametrize(
    ("parent", "intro", "whole_procedure"),
    [
        ("Replica upgrade procedure", "", True),
        ("Replica upgrade procedure", "Linux only.", True),
        ("Operations handbook", "", False),
        ("Procedure index", "", False),
        (
            "Replica upgrade procedure",
            "The following procedures are independent.",
            False,
        ),
    ],
)
def test_numbered_siblings_under_a_procedure_stay_together(
    parent, intro, whole_procedure
):
    result = _restart_recall(
        f"# {parent}\n\n{intro}\n\n"
        "## 1. Drain traffic\n\nWait for open transactions to finish.\n\n"
        "## 2. Run the migration\n\nApply cobaltpatch to the offline replica.\n\n"
        "## 3. Rejoin the cluster\n\nResume traffic after the integrity check.\n",
        "cobaltpatch",
    )

    (section,) = result.selected
    assert "Apply cobaltpatch" in section.content
    assert ("Wait for open transactions" in section.content) is whole_procedure
    assert ("Resume traffic" in section.content) is whole_procedure


def test_line_ending_copies_share_one_recall_slot():
    lesson = b"## Retention\n\nKeep junipercache entries for two days."
    crlf = lesson.replace(b"\n", b"\r\n")
    sources = [
        ("retention-a.md", crlf),
        ("retention-b.md", lesson),
        ("snapshots.md", b"## Snapshots\n\nRotate junipercache snapshots weekly."),
    ]
    sections = tuple(section_markdown(name, data)[0] for name, data in sources)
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
    assert result.selected[0].markdown.encode() == crlf
    assert result.selected[0].source_hash == hashlib.sha256(crlf).hexdigest()


def test_setext_headings_and_managed_navigation_do_not_rank_unrelated_links():
    content = b"Operations\n==========\n\nOnly on Linux.\n\nQueue drain\n-----------\n\nUse drainWorkerQueue.\n\n<!-- crewplane:topics -->\n- [Ignore](irrelevant.md)\n<!-- /crewplane:topics -->\n"
    (child,) = section_markdown("notes.md", content)
    assert child.headings == ("Operations", "Queue drain") and child.line == 6
    assert "Only on Linux." in child.scope and "irrelevant" not in child.content


@pytest.mark.parametrize(
    ("heading", "first", "shared"),
    [
        ("Prerequisite", True, True),
        ("Prerequisites", False, True),
        ("Scope", True, True),
        ("Scope", False, True),
        ("Scope:", False, True),
        ("Limitations:", True, True),
        ("Prerequisites for ledger maintenance", True, True),
        ("Prerequisite for Ledger Maintenance", False, True),
        ("Prerequisites for PostgreSQL:", True, False),
        ("Prerequisites for PostgreSQL", True, False),
    ],
)
def test_command_keeps_shared_sibling_condition_in_either_order(heading, first, shared):
    command = "### Command\n\nRun rotate_ledger()."
    condition = "Only run this command when the standby has caught up."
    restriction = f"### {heading}\n\n{condition}"
    children = (restriction, command) if first else (command, restriction)
    document = "\n\n".join(
        ("## Ledger maintenance", *children, "## Audit\n\nRead audit_log().")
    )

    sections = section_markdown("ops.md", document.encode())

    (rotation,) = [
        section for section in sections if "rotate_ledger()" in section.content
    ]
    (audit,) = [section for section in sections if "audit_log()" in section.content]
    assert (condition in rotation.content) == shared
    assert condition not in audit.content


@pytest.mark.parametrize("prefix", ["", "# Payments\n\nApplies only to staging.\n\n"])
def test_empty_child_heading_preserves_its_parent_lesson(prefix):
    rule = "Call billing_retry() only with an idempotency key."
    data = f"{prefix}## Billing retries\n\n{rule}\n\n### References\n\n"

    (section,) = section_markdown("billing.md", data.encode())

    assert rule in section.content
    assert section.headings[-1] == "Billing retries"
    if prefix:
        assert "Applies only to staging." in section.scope


def test_managed_navigation_with_leading_whitespace_adds_no_scope():
    (section,) = section_markdown(
        "MEMORY.md",
        b" \n<!-- crewplane:topics -->\n- [Queues](queues.md)\n<!-- /crewplane:topics -->\n\n"
        b"# Project memory\n\n## Retry\n\nUse bounded retry.\n",
    )
    assert section.scope == "# Project memory"


@pytest.mark.parametrize(
    ("prefix", "child", "exception_title"),
    [
        (b"## Payment retry\n\nRetry all charges.\n\n", b"###", b"Exceptions"),
        (b"# Payment retry\n\nRetry all charges.\n\n", b"##", b"Exceptions"),
        (
            b"# Overview\n\n# Payment retry\n\nRetry all charges.\n\n",
            b"##",
            b"Exceptions",
        ),
        (b"Retry all charges.\n\n", b"##", b"Exceptions"),
        (b"Retry all charges.\n\n# Payment retry\n\n", b"###", b"Exceptions"),
        (b"# Retry all charges\n\n", b"##", b"Exceptions"),
        (b"# Retry all charges\n\n", b"##", b"**Exceptions**"),
        (b"# Retry all charges\n\n", b"##", b"Only when an idempotency key is present"),
        (b"# Retry all charges\n\n", b"##", b"Except for charges without a key"),
    ],
)
def test_parent_instruction_is_excluded_when_its_exception_cannot_fit(
    prefix, child, exception_title
):
    sections = section_markdown(
        "payments.md",
        prefix
        + child
        + b" Backoff\n\nWait one second.\n\n"
        + child
        + b" "
        + exception_title
        + b"\n\nNever retry without an idempotency key.\n\n"
        + b"More retry details. " * 500,
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry charges"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert not result.rendered
    assert result.budget_exclusions == ids == (sections[0].identity,)
    assert "Retry all charges" in sections[0].content
    assert (child + b" Backoff").decode() in sections[0].markdown
    assert "Never retry without an idempotency key." in sections[0].markdown


@pytest.mark.parametrize(
    "qualification",
    [
        b"## Exceptions",
        b"Only\nwhen an idempotency key is present\n---",
        b"## Only if an idempotency key is present",
        b"## Only after recording an idempotency key",
        b"## Only<br>if an idempotency key is present",
        b"## Except when an idempotency key is missing",
        b"## Except on non-idempotent requests",
        b"## Unless an idempotency key is missing",
    ],
)
def test_first_heading_with_oversized_exceptions_leaves_peer_eligible(qualification):
    sections = section_markdown(
        "payments.md",
        b"# Retry all charges\n\n## Backoff\n\nWait one second.\n\n"
        + qualification
        + b"\n\nNever retry without an idempotency key.\n\n"
        + b"More retry details. " * 500
        + b"\n\n# Refund retry\n\nRetry refunds after recording the ledger entry.\n",
    )
    query = build_query(
        (
            QueryContribution(
                kind="literal", source="test", text="retry charges refunds"
            ),
        )
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    oversized, peer = sections
    assert result.budget_exclusions == (oversized.identity,)
    assert result.selected == (peer,)
    assert "Retry refunds after recording the ledger entry." in result.rendered


@pytest.mark.parametrize(
    ("parent", "scope", "child"),
    [
        (b"# Runbooks", b"Linux only.", b"##"),
        (b"# Engineering handbook", b"The tasks below are independent.", b"##"),
        (
            b"# Runbooks",
            b"These procedures are independent.\r\n \t\r\nLinux only.",
            b"##",
        ),
        (
            b"# Database procedures",
            b"These procedures apply only to the billing and ledger databases.",
            b"##",
        ),
        (b"# Deployment", b"Applies only to staging or production.", b"##"),
        (
            b"# Project memory\n\n## Billing database",
            b"These procedures apply only to the billing database.",
            b"###",
        ),
        (
            b"# Project memory\n\n## Billing database",
            b"These procedures apply only to the billing\ndatabase.",
            b"###",
        ),
    ],
)
def test_short_runbook_keeps_shared_intro_when_another_runbook_cannot_fit(
    parent, scope, child
):
    sections = section_markdown(
        "runbooks.md",
        parent
        + b"\n\n"
        + scope
        + b"\n\n"
        + child
        + b" Restart\n\nRun queueRestart.\n\n"
        + child
        + b" Troubleshooting\n\nFor queueRestart diagnostics, inspect the log.\n\n"
        + b"More diagnostics. " * 500,
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert scope.decode() in result.rendered
    assert "Run queueRestart." in result.rendered
    assert "More diagnostics." not in result.rendered
    assert len(result.budget_exclusions) == 1


@pytest.mark.parametrize(
    "rule",
    [
        "These procedures are independent.\n\nRetry declined payments.",
        "These procedures apply only to staging and retry declined payments.",
        "These procedures apply only to staging and then restart services.",
        "These procedures apply only to the gateway and restart services.",
    ],
)
def test_compound_parent_rule_keeps_a_plainly_titled_exception(rule):
    (section,) = section_markdown(
        "runbooks.md",
        (
            f"# Payment procedures\n\n{rule}\n\n"
            "## Settled charges\n\nNever retry a settled charge.\n\n"
            "## Audit trail\n\nRecord the outcome in SettlementAudit.\n"
        ).encode(),
    )
    assert rule in section.content
    assert "Never retry a settled charge." in section.content
    assert "Record the outcome" in section.content


@pytest.mark.parametrize(
    "qualification",
    [
        b"",
        b"## Exceptions\n\nNever retry a settled charge.\n\n",
        b"## Only if an idempotency key is present\n\n"
        b"### Verification\n\nNever retry a settled charge.\n\n",
    ],
)
def test_later_step_recalls_its_prerequisite(qualification):
    sections = section_markdown(
        "billing.md",
        b"# Billing procedure\n\nRun both steps in order.\n\n"
        b"## Step 1\n\nVerify an idempotency key.\n\n"
        + qualification
        + b"## Step 2\n\nCall chargeRetry.\n",
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="chargeRetry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert len(result.selected) == 1
    assert "Run both steps in order." in result.rendered
    if qualification:
        assert "Never retry a settled charge." in result.rendered
        assert qualification.decode().strip() in result.rendered
    assert result.rendered.index("Verify an idempotency key.") < result.rendered.index(
        "Call chargeRetry."
    )


@pytest.mark.parametrize(
    "placement",
    [
        "between",
        "trailing_platform",
        "trailing_platform_subsection",
        "trailing_platform_that_follow",
        "trailing_platform_section",
        "oversized_trailing_platform_section",
        "oversized_trailing_platform_subsection",
        "oversized_trailing_platform_that_follow",
        "oversized_trailing_platform_from_first_step_section",
        "nested_trailing_platform_section",
        "oversized_nested_trailing_platform_section",
        "nested_local_checks",
        "trailing_two_checks",
        "oversized_trailing_two_checks",
        "trailing",
        "oversized_trailing",
    ],
)
def test_numbered_procedure_keeps_its_conditional_branches(placement):
    start = b"# Maintenance runbook\n\n## Step 1\n\nRecord the active lease.\n\n"
    action = b"## Step 2\n\nCall queueRestart.\n\n"
    platform_checks = (
        b"## Only on macOS\n\nConfirm the launchd job is loaded.\n\n"
        b"## Only on Linux\n\nConfirm the systemd unit is active.\n\n"
    )
    trailing_check = (
        b"## Only if an idempotency key is present\n\n"
        b"### Verification\n\nVerify that the key matches the active lease.\n\n"
    )
    if placement == "between":
        data = start + platform_checks + action
    elif placement == "nested_local_checks":
        trailing_check = b"### Check 1\n\nVerify the lease.\n"
        data = (
            start
            + action
            + b"### Step 1\n\nRun the following check.\n\n"
            + trailing_check
            + b"\n## Platform checks\n\n"
            + b"Independent dashboard details. " * 400
        )
    elif placement.endswith("two_checks"):
        trailing_check = (
            b"## Check 1\n\nRecord the lease.\n\n"
            b"## Check 2\n\nVerify the systemd unit.\n\n"
        )
        data = (
            start + action + b"Run both of the following checks.\n\n" + trailing_check
        )
        if placement.startswith("oversized"):
            data += b"Required systemd verification details. " * 400
    elif "trailing_platform" in placement:
        if placement.endswith("_section"):
            platform_checks = b"## Platform checks\n\n" + platform_checks.replace(
                b"## Only", b"### Only"
            )
        if placement.endswith("subsection"):
            instruction = (
                b"### Completion criteria\n\n"
                b"Run the required platform checks immediately below.\n\n"
            )
        elif "nested" in placement:
            instruction = b"### Step 1\n\nRun the required platform checks below.\n\n"
        elif placement.endswith("that_follow"):
            instruction = b"Run the platform checks that follow.\n\n"
        else:
            instruction = b"Run the required platform checks immediately below.\n\n"
        if "from_first_step" in placement:
            data = (
                start
                + b"After Step 2, run the required platform checks below.\n\n"
                + action
                + platform_checks
            )
        else:
            data = start + action + instruction + platform_checks
        if placement.startswith("oversized"):
            data += b"Required systemd verification details. " * 400
    else:
        data = start + action + trailing_check
        if placement == "oversized_trailing":
            data += b"Required verification details. " * 400
    data += b"\n\n## Monitoring\n\nInspect the dashboard.\n"
    sections = section_markdown("maintenance.md", data)
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if placement.startswith("oversized"):
        assert not result.selected
    else:
        assert len(result.selected) == 1
        assert "Record the active lease." in result.rendered
        assert "Call queueRestart." in result.rendered
        required = (
            platform_checks
            if placement == "between" or "trailing_platform" in placement
            else trailing_check
        )
        assert required.decode().strip() in result.rendered
        assert "Inspect the dashboard." not in result.rendered
        assert "Independent dashboard details." not in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    "parent", [b"# Maintenance runbook\n\n", b""], ids=["titled", "untitled"]
)
@pytest.mark.parametrize("file_wide", [True, False], ids=["file-wide", "step-specific"])
@pytest.mark.parametrize("after_rollback", [False, True])
def test_numbered_steps_apply_exceptions_only_within_their_scope(
    oversized, parent, file_wide, after_rollback
):
    restriction = b"Never perform this operation in production."
    exception_scope = b"all procedures" if file_wide else b"Step 2"
    exception = (
        b"## Exceptions for "
        + exception_scope
        + b"\n\n"
        + restriction
        + (b" Required verification details." * 400 if oversized else b"")
        + b"\n\n"
    )
    rollback = b"## Rollback\n\nCall queueRollback.\n\n"
    sections = section_markdown(
        "maintenance.md",
        parent + b"## Step 1\n\nRecord the active lease.\n\n"
        b"## Step 2\n\nCall queueRestart.\n\n"
        + (rollback + exception if after_rollback else exception + rollback),
    )

    for action in ("queueRestart", "queueRollback"):
        query = build_query(
            (QueryContribution(kind="literal", source="test", text=action),)
        )
        role = RoleRetrieval(
            PreparedMemory("a" * 64, sections), "work", "executor", query
        )
        ids = LexicalCorpus(sections).rank(query)
        result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
        procedures = tuple(
            section
            for section in result.selected
            if f"Call {action}." in section.markdown
        )
        needs_restriction = file_wide or action == "queueRestart"
        if oversized and needs_restriction:
            assert not procedures
            if file_wide:
                assert not result.selected
        else:
            (procedure,) = procedures
            assert (restriction.decode() in procedure.content) == needs_restriction
            if action == "queueRestart" and not file_wide and not after_rollback:
                assert procedure.markdown.encode().endswith(exception.rstrip())
            if action == "queueRollback":
                assert "Call queueRestart." not in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
def test_document_wide_exception_applies_across_top_level_headings(oversized):
    restriction = b"Never perform these operations in production."
    sections = section_markdown(
        "maintenance.md",
        b"# Maintenance\n\n## Step 1\n\nRecord the active lease.\n\n"
        b"## Step 2\n\nCall queueRestart.\n\n"
        b"## Exceptions for this document\n\n"
        + restriction
        + (b" Required verification details." * 400 if oversized else b"")
        + b"\n\n# Rollback\n\nCall queueRollback.\n",
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRollback"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    if oversized:
        assert not result.selected
    else:
        (rollback,) = (
            section
            for section in result.selected
            if "Call queueRollback." in section.markdown
        )
        assert restriction.decode() in rollback.content
        assert "Call queueRestart." not in rollback.content


def test_retired_document_exception_does_not_affect_unrelated_actions():
    result = _restart_recall(
        "# Maintenance\n\n## Retired example\n\n"
        "### Exceptions for this document\n\n"
        + "Obsolete restriction details. " * 400
        + "\n\n## Restart\n\nCall queueRestart.\n"
    )

    assert "Call queueRestart." in result.rendered
    assert "Obsolete restriction details." not in result.rendered


def test_shared_document_restriction_carries_its_source_scope():
    sections = section_markdown(
        "maintenance.md",
        b"# Staging queues only\n\nThis applies to the sandbox.\n\n"
        b"## Exceptions for this document\n\nNever restart a draining queue.\n\n"
        b"# Production\n\nFor recovery, call queueRestore.\n",
    )
    (production,) = (
        section for section in sections if section.headings == ("Production",)
    )
    assert production.scope.splitlines()[0] == "# Staging queues only"
    assert "This applies to the sandbox." in production.scope
    assert "Never restart a draining queue." in production.scope


def test_shared_document_restriction_does_not_repeat_a_local_introduction():
    introduction = b"Applies to staging queues. " + b"Use staging only. " * 235
    sections = section_markdown(
        "maintenance.md",
        b"# Maintenance\n\n" + introduction + b"\n\n"
        b"## Exceptions for this document\n\nSkip disabled queues.\n\n"
        b"## Restart\n\nCall queueRestart.\n\n"
        b"# Rollback\n\nCall queueRollback.\n",
    )
    for action in ("queueRestart", "queueRollback"):
        query = build_query(
            (QueryContribution(kind="literal", source="test", text=action),)
        )
        role = RoleRetrieval(
            PreparedMemory("a" * 64, sections), "work", "executor", query
        )
        ids = LexicalCorpus(sections).rank(query)
        result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
        assert f"Call {action}." in result.rendered
        assert result.rendered.count(introduction.decode()) == 1
        assert "Skip disabled queues." in result.rendered


@pytest.mark.parametrize(
    "procedure",
    [
        b"# Restart\n\n",
        b"# Maintenance\n\n## Step 1\n\nCall queueRestart and run the check below.\n\n"
        b"## Check 1\n\n",
    ],
)
def test_document_restriction_does_not_repeat_a_copied_introduction(procedure):
    introduction = b"Verify queueRestart. " + b"Use staging only. " * 235
    sections = section_markdown(
        "maintenance.md",
        procedure + introduction + b"\n\n"
        b"### Exceptions for this document\n\nSkip disabled queues.\n",
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert len(result.selected) == 1
    assert result.rendered.count(introduction.decode()) == 1
    assert "Skip disabled queues." in result.rendered


@pytest.mark.parametrize("procedure", ["Restart", "Backup"])
def test_document_restriction_does_not_repeat_an_inherited_introduction(procedure):
    introduction = b"Use staging only. " * 235 + b"Confirm the environment."
    sections = section_markdown(
        "maintenance.md",
        b"# Maintenance\n\n## Restart\n\nCall queueRestart.\n\n"
        b"## Backup\n\nCall queueBackup.\n\n"
        b"## Exceptions\n\n" + introduction + b"\n\n"
        b"### Exceptions for this document\n\nSkip disabled queues.\n",
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text=f"queue{procedure}"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    (selected,) = result.selected
    assert selected.headings[-1] == procedure
    assert selected.content.count(introduction.decode()) == 1
    assert selected.content.index("## Exceptions\n") < selected.content.index(
        "### Exceptions for this document"
    )
    assert "Skip disabled queues." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    ("steps", "exception_heading"),
    [
        (b"", b"Exceptions for Step 1"),
        (b"", b"Exceptions for this document"),
        (b"", b"Exceptions"),
        (b"", b"Except during failover"),
        (
            b"## Step 1\n\nRecord the active lease.\n\n## Step 2\n\n",
            b"Exceptions for Step 1",
        ),
    ],
)
def test_exception_preserves_consecutive_required_checks(
    oversized, steps, exception_heading
):
    sections = section_markdown(
        "maintenance.md",
        b"# Maintenance\n\n"
        + (steps or b"## Step 1\n\n")
        + b"Call queueRestart and run both checks below.\n\n"
        b"## Check 1\n\nVerify the lease.\n\n"
        b"## " + exception_heading + b"\n\nSkip disabled queues.\n\n"
        b"## Check 2\n\nVerify the queue length.\n"
        + (b"Required verification details. " * 400 if oversized else b""),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    if oversized:
        assert not result.selected
    else:
        assert len(result.selected) == 1
        assert "Verify the lease." in result.rendered
        assert "Skip disabled queues." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("intermediate_level", [False, True])
@pytest.mark.parametrize("child_check", [False, True], ids=["peer", "child"])
@pytest.mark.parametrize(
    ("outer_heading", "prior_step"),
    [("Step 1", False), ("Restart", False), ("Restart", True)],
    ids=["outer-step", "ordinary-heading", "ordinary-heading-after-step"],
)
@pytest.mark.parametrize(
    "checks",
    [
        "both checks below",
        "Check 1 and Check 2 below",
        "both checks below, starting with Check 1",
        "the following checks",
        "the following checks, starting with Check 1",
    ],
)
def test_required_checks_continue_at_an_enclosing_heading_level(
    oversized, intermediate_level, child_check, outer_heading, prior_step, checks
):
    step_level = 4 if intermediate_level else 3
    step = "### Step 3\n\n#### Step 2" if intermediate_level else "### Step 2"
    local_check = "#" * (step_level + child_check) + " Check 1"
    preamble = (
        "## Step 1\n\n" + "Independent step details. " * 400 + "\n\n"
        if prior_step
        else ""
    )
    data = (
        preamble + f"## {outer_heading}\n\nRecord the active lease.\n\n"
        f"{step}\n\nCall queueRestart and run {checks}.\n\n"
        f"{local_check}\n\nVerify the lease.\n\n"
        "## Check 2\n\nVerify the queue length.\n"
        + ("Required verification details. " * 400 if oversized else "")
    )
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Call queueRestart" in result.rendered
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
def test_named_checks_survive_intervening_peer_notes(oversized):
    sections = section_markdown(
        "maintenance.md",
        b"## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        b"## Check 1\n\nVerify the lease.\n\n"
        b"## Notes\n\nLog the operator.\n\n"
        b"## Check 2\n\nVerify the queue length.\n"
        + (b"Required verification details. " * 400 if oversized else b""),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Call queueRestart" in result.rendered
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("heading", ["##", "###"], ids=["peer", "child"])
@pytest.mark.parametrize("nested", [False, True], ids=["one-level", "two-levels"])
@pytest.mark.parametrize(
    ("wrapper", "requirement"),
    [
        ("Validation", "Check 1 and Check 2 below"),
        ("Validation", "the following checks"),
        ("Verification", "Check 1 and Check 2 below"),
        ("Verification", "the following checks"),
    ],
)
def test_required_checks_follow_a_wrapper(
    oversized, heading, nested, wrapper, requirement
):
    check = heading + "#" * (2 if nested else 1)
    data = (
        f"## Step 1\n\nCall queueRestart and run {requirement}.\n\n"
        f"{heading} {wrapper}\n\nLog the operator.\n\n"
        + (
            f"{heading}# Prerequisites\n\nCheck the queue configuration.\n\n"
            if nested
            else ""
        )
        + f"{check} Check 1\n\nVerify the lease.\n\n"
        f"{check} Check 2\n\nVerify the queue length.\n"
        + ("Required verification details. " * 400 if oversized else "")
    )
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert len(result.selected) == 1
        assert "Call queueRestart" in result.rendered
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("wrapper", ["##", "###"], ids=["peer", "child"])
@pytest.mark.parametrize(
    "requirement", ["Check 1 and Check 2 below", "the following checks"]
)
@pytest.mark.parametrize("has_appendix_check", [False, True])
def test_large_appendix_does_not_exclude_completed_procedure(
    wrapper, requirement, has_appendix_check
):
    appendix_check = (
        f"\n\n{wrapper}## Check 1\n\nVerify the backup." if has_appendix_check else ""
    )
    sections = section_markdown(
        "maintenance.md",
        (
            f"## Step 1\n\nCall queueRestart and run {requirement}.\n\n"
            f"{wrapper} Validation\n\nLog the operator.\n\n"
            f"{wrapper}# Check 1\n\nVerify the lease.\n\n"
            f"{wrapper}# Check 2\n\nVerify the queue length.\n\n"
            f"{wrapper}# Appendix\n\n"
            + "Background for the operator. " * 400
            + appendix_check
        ).encode(),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert len(result.selected) == 1
    assert "Call queueRestart" in result.rendered
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered
    assert "Appendix" not in result.rendered
    appendix = next(s for s in sections if "Appendix" in s.headings)
    assert "Verify the backup." not in result.rendered
    assert appendix.headings[appendix.headings.index("Appendix") - 1] == "Validation"
    assert "Log the operator." in appendix.scope
    if wrapper == "##":
        assert "Call queueRestart" not in appendix.content


@pytest.mark.parametrize("wrapper", ["##", "###"], ids=["peer", "child"])
@pytest.mark.parametrize(
    "requirement", ["Check 1 and Check 2 below", "the following checks"]
)
@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("appendix", ["", "Appendix"])
@pytest.mark.parametrize("exception", ["Exceptions", "Exceptions for Step 1"])
def test_wrapper_exception_stays_with_required_checks(
    wrapper, requirement, oversized, appendix, exception
):
    sections = section_markdown(
        "maintenance.md",
        (
            f"## Step 1\n\nCall queueRestart and run {requirement}.\n\n"
            f"{wrapper} Validation\n\nLog the operator.\n\n"
            f"{wrapper}# Check 1\n\nVerify the lease.\n\n"
            f"{wrapper}# Check 2\n\nVerify the queue length.\n\n"
            + (
                f"{wrapper}# {appendix}\n\n" + "Other operator notes. " * 400 + "\n\n"
                if appendix
                else ""
            )
            + f"{wrapper}# {exception}\n\nSkip this step during recovery.\n"
            + ("Required exception details. " * 400 if oversized else "")
        ).encode(),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert len(result.selected) == 1
        assert "Call queueRestart" in result.rendered
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered
        assert "Skip this step during recovery." in result.rendered
        assert "Other operator notes." not in result.rendered


@pytest.mark.parametrize(
    ("wrapper", "last_check"),
    [("Verification", "Final check"), ("Only on Linux", "Check 2")],
)
@pytest.mark.parametrize("last_check_size", ["fitting", "oversized", "absent"])
@pytest.mark.parametrize(
    "appendix", ["", "### Appendix\n\n#### Check 1\n\nVerify a backup.\n"]
)
def test_counted_checks_remain_required_under_peer_wrappers(
    wrapper, last_check, last_check_size, appendix
):
    sections = section_markdown(
        "maintenance.md",
        (
            "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
            f"## {wrapper}\n\nLog the operator.\n\n"
            "### Check 1\n\nVerify the lease.\n\n"
            + appendix
            + (
                f"\n### {last_check}\n\nVerify the queue length.\n"
                if last_check_size != "absent"
                else ""
            )
            + (
                "Required verification details. " * 400
                if last_check_size == "oversized"
                else ""
            )
        ).encode(),
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if last_check_size != "fitting":
        assert not result.selected
        if last_check_size == "oversized":
            assert result.budget_exclusions
    else:
        assert len(result.selected) == 1
        assert "Call queueRestart" in result.rendered
        assert wrapper in result.rendered
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize(
    ("requirement", "checks", "expected"),
    [
        ("the following checks", "", False),
        ("the following checks", "### Notes\n\nNo checks here.\n", False),
        (
            "the following checks",
            "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n",
            True,
        ),
        (
            "the following checks",
            "1. Check 1: Verify the lease.\n\n"
            "## Step 2\n\nVerify the queue length and run the following checks.\n",
            False,
        ),
        (
            "Check 1 and Check 2 below",
            "1. **Check 1:** Verify the lease.\n2. Check 2. Verify the queue length.\n",
            True,
        ),
        (
            "Check 1 and Check 2 below",
            "1. Check 1: Verify the lease.\n2. Check 1: Verify the queue length.\n",
            False,
        ),
        (
            "Check 1 and Check 2 below",
            "## Only on Linux\n\n### Check 1\n\nVerify the lease.\n\n"
            "## Only on macOS\n\n### Check 2\n\nVerify the queue length.\n",
            True,
        ),
    ],
)
def test_procedure_requires_applicable_checks_in_lists_and_wrappers(
    requirement, checks, expected
):
    data = f"## Step 1\n\nCall queueRestart and run {requirement}.\n\n{checks}"
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if expected:
        (procedure,) = result.selected
        assert procedure.markdown == data.rstrip()
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered
    else:
        assert not result.selected


def _restart_recall(data, action="queueRestart"):
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text=action),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    return select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")


@pytest.mark.parametrize("waiver", ["Exceptions", "Exceptions for all procedures"])
@pytest.mark.parametrize("oversized", [False, True])
def test_shared_waiver_inherits_its_own_peer_check(oversized, waiver):
    check = "Verify the staging lease." + (
        " Required detail." * 600 if oversized else ""
    )
    data = (
        "## Recovery drills\n\n"
        "### Restart\n\nCall queueRestart.\n\n"
        "### Rebuild\n\nCall queueRebuild.\n\n"
        f"### {waiver}\n\nUse the staging waiver only after Check 1 below.\n\n"
        f"### Check 1\n\n{check}\n"
    )
    for action in ("queueRestart", "queueRebuild"):
        result = _restart_recall(data, action)
        if oversized:
            assert not result.selected
            assert result.budget_exclusions
        else:
            (procedure,) = (s for s in result.selected if action in s.markdown)
            assert procedure.content.count(check) == 1
            assert "Use the staging waiver" in procedure.content


def test_dotted_step_waiver_follows_its_exact_identifier():
    sections = section_markdown(
        "maintenance.md",
        b"## Step 1.1\n\nCall queueRestart.\n\n"
        b"## Notes\n\nRecord the date.\n\n"
        b"## Step 1.2\n\nCall queueRebuild.\n\n"
        b"## Exceptions for Step 1.1\n\nSkip restart only after Check 1 below.\n\n"
        b"## Check 1\n\nConfirm the maintenance window.\n",
    )
    restart = next(s for s in sections if "Call queueRestart." in s.markdown)
    rebuild = next(s for s in sections if "Call queueRebuild." in s.markdown)
    for text in (
        "Skip restart only after Check 1 below.",
        "Confirm the maintenance window.",
    ):
        assert text in restart.content
        assert text not in rebuild.content


@pytest.mark.parametrize("nested", [False, True])
def test_copied_verification_intro_preserves_background_ancestry(nested):
    heading = "## Procedures\n\n###" if nested else "##"
    data = (
        f"{heading} Restart\n\nCall queueRestart after Check 1 below.\n\n"
        "## Verification\n\nUse the current ticket.\n\n"
        "### Background\n\n" + "Archive details. " * 600 + "\n\n"
        "### Check 1\n\nVerify the issuer.\n"
    )
    (restart,) = _restart_recall(data).selected
    assert restart.headings == (("Procedures", "Restart") if nested else ("Restart",))
    assert "Verify the issuer." in restart.content
    assert "Archive details." not in restart.content
    background = next(
        s
        for s in section_markdown("run.md", data.encode())
        if "Archive details." in s.markdown
    )
    assert background.headings == ("Verification", "Background")
    assert "Use the current ticket." in background.scope
    assert "queueRestart" not in background.scope


def test_matched_local_check_leaves_later_procedure_retrievable():
    data = (
        "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
        "### Check 1\n\nVerify the issuer.\n\n"
        "### Rebuild\n\nCall queueRebuild.\n"
    )
    (restart,) = _restart_recall(data + "Archive detail. " * 600).selected
    assert "Verify the issuer." in restart.content
    assert "queueRebuild" not in restart.content
    assert any(
        "Rebuild" in s.headings and "Call queueRebuild." in s.markdown
        for s in _restart_recall(data, "queueRebuild").selected
    )


@pytest.mark.parametrize("check_range", ["2 through 4", "2 through Check 4"])
def test_ordering_range_never_delivers_only_its_first_member(check_range):
    data = (
        "## Restart\n\nCall queueRestart. Run the following checks: Check 1, "
        f"starting with the lease issuer, then repeat Checks {check_range}.\n\n"
        + "".join(f"## Check {n}\n\nVerify item {n}.\n\n" for n in range(1, 5))
    )
    result = _restart_recall(data)
    assert all(
        "Verify item 3." in s.content and "Verify item 4." in s.content
        for s in result.selected
        if "Call queueRestart." in s.content
    )


@pytest.mark.parametrize(
    "layout", ["intact", "peer checks", "local list and peer checks"]
)
def test_compound_counted_request_preserves_the_authored_scope(layout):
    request = (
        "## Restart\n\nCall queueRestart. Run the following two checks for the lease, "
        "and the queue requires two health checks of its own. Both checks below are mandatory.\n\n"
    )
    queue = (
        "## Check 1\n\nVerify the queue.\n\n## Check 2\n\nConfirm its owner.\n"
        if layout == "peer checks"
        else "1. Verify the queue.\n2. Confirm its owner.\n"
    )
    data = request + queue
    if layout == "intact":
        (procedure,) = _restart_recall(data).selected
        assert procedure.markdown == data.rstrip()
    else:
        data += "\n## Lease checks\n\n1. Confirm the lease issuer.\n2. Confirm its expiration.\n"
        assert all(
            "Confirm the lease issuer." in s.content
            and "Confirm its expiration." in s.content
            for s in _restart_recall(data).selected
            if "Call queueRestart." in s.content
        )


def test_verification_does_not_share_a_procedure_owned_restriction():
    data = (
        "## Outside\n\nCall queueRestart after Check 1 below.\n\n"
        "## Verification\n\n### Check 1\n\nVerify the ticket.\n\n"
        "### Linux audit\n\nRead the audit log.\n\n"
        "### Only on Linux\n\nApply this check to the Linux restart below.\n\n"
        + ("Required Linux detail. " * 500)
        + "\n\n"
        "### Linux restart\n\nCall hostRestart.\n\n"
        "#### Exceptions\n\nUse the approved ticket.\n"
    )
    (outside,) = _restart_recall(data).selected
    assert "Verify the ticket." in outside.content
    assert "Required Linux detail." not in outside.content
    host = _restart_recall(data, "hostRestart")
    assert "Call hostRestart." not in host.rendered
    assert host.budget_exclusions


def test_failure_chain_bounds_intermediate_spans(monkeypatch):
    monkeypatch.setattr(markdown, "MAX_EXPANDED_SECTION_BYTES", 8192)

    def runbook(count):
        return (
            "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
            + "".join(
                f"## Check {index}\n\nConfirm the lease.\n\n"
                f"## On failure\n\nComplete Check {index + 1} below.\n\n"
                for index in range(1, count)
            )
            + f"## Check {count}\n\nStop and report.\n"
        )

    assert "Stop and report." in _restart_recall(runbook(3)).rendered
    with pytest.raises(SectionBudgetExceeded, match="preparation budget"):
        _restart_recall(runbook(16))


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("outer_scope", [False, True], ids=["wrapper", "outer-scope"])
def test_only_recall_nested_step_with_exception_from_outer_wrapper(
    oversized, outer_scope
):
    result = _restart_recall(
        "## Step 1\n\nRecord the active lease.\n\n"
        "### Step 2\n\nCall queueRestart and run both checks below.\n\n"
        "## Validation\n\n### Check 1\n\nVerify the lease.\n\n"
        "### Check 2\n\nVerify the queue length.\n\n"
        + ("## Notes\n\nRecord the operator.\n\n##" if outer_scope else "###")
        + " Exceptions for Step 2\n\nSkip this step during recovery.\n"
        + ("Required exception details. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Call queueRestart" in result.rendered
        assert "Verify the queue length." in result.rendered
        assert "Skip this step during recovery." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("retired_step", [False, True])
@pytest.mark.parametrize("exception_heading", ["##", "###"])
def test_nested_step_without_check_request_keeps_its_named_exception(
    oversized, retired_step, exception_heading
):
    result = _restart_recall(
        "## Step 1\n\nRecord the active lease.\n\n"
        "### Step 2\n\nCall queueRestart.\n\n"
        "## Notes\n\nRecord the operator.\n\n"
        + (
            "### Retired example\n\n#### Step 2\n\nRecord a backup.\n\n"
            if retired_step
            else ""
        )
        + f"{exception_heading} Exceptions for Step 2\n\nSkip this step during recovery.\n"
        + ("Required exception details. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Call queueRestart." in result.rendered
        assert "Skip this step during recovery." in result.rendered


@pytest.mark.parametrize("last_check_size", ["fitting", "oversized", "absent"])
def test_counted_checks_skip_appendix_before_first_real_check(last_check_size):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
        "## Verification\n\n### Appendix\n\n#### Check 1\n\nVerify a backup.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        + (
            "### Final check\n\nVerify the queue length.\n"
            if last_check_size != "absent"
            else ""
        )
        + ("Required details. " * 600 if last_check_size == "oversized" else "")
    )
    if last_check_size == "fitting":
        assert "Call queueRestart" in result.rendered
        assert "Verify the queue length." in result.rendered
    else:
        assert not result.selected
        if last_check_size == "oversized":
            assert result.budget_exclusions


def test_named_checks_can_span_ordinary_wrappers():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "### Verification\n\n#### Lease\n\n##### Check 1\n\nVerify the lease.\n\n"
        "#### Queue\n\n##### Check 2\n\nVerify the queue length.\n"
    )
    assert "Call queueRestart" in result.rendered
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
def test_open_check_sequence_continues_across_appendix(oversized):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        "## Verification\n\n### Check 1\n\nVerify the lease.\n\n"
        "### Appendix\n\n" + "Background for the operator. " * 400 + "\n\n"
        "### Final check\n\nVerify the queue length.\n"
        + ("Required details. " * 600 if oversized else "")
    )
    assert bool(result.selected) != oversized
    if oversized:
        assert result.budget_exclusions
    else:
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered
        assert "Background for the operator." not in result.rendered


def test_check_heading_cannot_satisfy_requirement_in_its_own_body():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart.\n\n"
        "### Check 1\n\nRun Check 1 below before restarting.\n"
    )
    assert not result.selected


def test_list_checks_follow_their_individual_requests():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "### Verification\n\n1. Check 1: Verify the lease.\n\n"
        "Run Check 2 below before restarting.\n\n"
        "2. Check 2: Verify the queue length.\n"
    )
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("continuation", ["", "- "], ids=["paragraph", "sublist"])
def test_matched_list_item_carries_checks_from_continuation_paragraph(
    complete, continuation
):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification\n\n1. **Check 1:** Verify the lease.\n\n"
        f"   {continuation}Then run Check 2 below.\n"
        + ("2. Check 2: Verify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("instruction", ["", "\n\n   Verify the lease."])
def test_required_list_check_needs_substantive_instructions(instruction):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification\n\n1. **Check 1:**" + instruction + "\n"
    )
    assert bool(result.selected) == bool(instruction)
    if instruction:
        assert "Verify the lease." in result.rendered


@pytest.mark.parametrize(
    "instruction", ["", " Verify the lease.", "\n\n- Check that the queue is empty."]
)
def test_required_check_heading_can_contain_its_instructions(instruction):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "### Check 1:" + instruction + "\n"
    )
    assert bool(result.selected) == bool(instruction)


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wrapper", ["", "## Verification\n\n"])
@pytest.mark.parametrize("request_in_title", [False, True])
def test_matched_check_heading_carries_its_following_check(
    complete, wrapper, request_in_title
):
    check = (
        "### Check 1 — Verify the lease, then run Check 2 below.\n"
        if request_in_title
        else "### Check 1\n\nVerify the lease. Then run Check 2 below.\n"
    )
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        + wrapper
        + check
        + ("\n### Check 2\n\nVerify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("peer_wrapper", [False, True])
def test_open_check_sequence_rejects_an_empty_final_list_item(peer_wrapper):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        + ("## Verification\n\n" if peer_wrapper else "")
        + "1. Check 1: Verify the lease.\n2. **Check 2:**\n"
    )
    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
def test_open_check_sequence_requires_instructions_for_a_final_heading(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        "## Verification\n\n### Check 1\n\nVerify the lease.\n\n"
        "### Final check\n" + ("\nVerify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
def test_quoted_warning_can_require_a_live_check(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart.\n\n"
        "> **Warning:** Run Check 1 below before restarting.\n\n"
        "> Example:\n> 1. Check 1: Skip the lease.\n"
        + ("\n### Check 1\n\nVerify the lease.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered


def test_quoted_retired_example_cannot_require_a_live_check():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "> **Retired example:**\n>\n> Run Check 9 below.\n\n"
        "### Check 1\n\nVerify the lease.\n"
    )
    assert "Call queueRestart" in result.rendered
    assert "Verify the lease." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
def test_retired_check_list_cannot_override_current_checks(oversized):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "## Verification\n\n### Retired example\n\n"
        "1. Check 1: Skip the lease.\n2. Check 2: Skip the queue.\n\n"
        "### Current instructions\n\n"
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n"
        + ("   Required verification details. " * 400 if oversized else "")
    )
    assert bool(result.selected) != oversized
    if oversized:
        assert result.budget_exclusions
    else:
        assert "Verify the lease." in result.rendered
        assert "Skip the lease." not in result.rendered


@pytest.mark.parametrize(
    "duplicate",
    [
        "3. Check 1: Verify a different lease.\n",
        "\n### Check 1\n\nVerify a different lease.\n",
    ],
)
def test_competing_live_check_definitions_exclude_the_procedure(duplicate):
    assert not _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "## Verification\n\n1. Check 1: Verify the lease.\n"
        "2. Check 2: Verify the queue length.\n" + duplicate
    ).selected


@pytest.mark.parametrize("oversized", [False, True])
def test_numbered_heading_can_supply_a_nested_list_check(oversized):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        "1. Check 2: Verify the queue length.\n\n"
        "#### On failure\n\nStop the restart and retain the lease.\n"
        + ("Required failure instructions. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered
        assert "Stop the restart and retain the lease." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    "checks",
    [
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n\n",
        "### Check 1\n\nVerify the lease.\n\n### Check 2\n\nVerify the queue length.\n\n",
    ],
    ids=["list", "headings"],
)
def test_verification_retains_its_failure_instructions(oversized, checks):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "## Verification\n\n"
        + checks
        + "### On failure\n\nStop the restart and retain the lease.\n"
        + ("Required failure instructions. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Verify the lease." in procedure.markdown
        assert "Verify the queue length." in procedure.markdown
        assert "Stop the restart and retain the lease." in procedure.markdown


@pytest.mark.parametrize("second_check", ["missing", "before", "after"])
def test_matched_verification_wrapper_carries_its_title_prerequisite(second_check):
    check = "### Check 2\n\nVerify the queue length.\n\n"
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification (run Check 2 below)\n\n"
        + (check if second_check == "before" else "")
        + "### Check 1\n\nVerify the lease.\n\n"
        + (check if second_check == "after" else "")
    )

    assert bool(result.selected) == (second_check != "missing")
    if result.selected:
        (procedure,) = result.selected
        assert "Verify the lease." in procedure.markdown
        assert "Verify the queue length." in procedure.markdown


@pytest.mark.parametrize("check_size", [0, 1, 400])
@pytest.mark.parametrize("titled_wrapper", [False, True])
@pytest.mark.parametrize(
    "failure_check_heading",
    ["## Check 2", "### Check 2", "### Final verification\n\n#### Check 2"],
)
def test_verification_failure_branch_keeps_its_required_check(
    check_size, titled_wrapper, failure_check_heading
):
    wrapper = "## Verification"
    if titled_wrapper:
        wrapper += " (run Check 3 below)"
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        f"{wrapper}\n\n### Check 1\n\nVerify the lease.\n\n"
        + ("### Check 3\n\nVerify the queue.\n\n" if titled_wrapper else "")
        + "### On failure\n\nRun Check 2 below before retrying.\n\n"
        + (
            f"{failure_check_heading}\n\n"
            + "Verify the recovery ticket. " * check_size
            + "\n"
            if check_size
            else ""
        )
    )

    assert bool(result.selected) == (check_size == 1)
    if result.selected:
        (procedure,) = result.selected
        assert "before retrying" in procedure.markdown
        assert "Verify the recovery ticket." in procedure.markdown


@pytest.mark.parametrize("check_count", [0, 1, 2])
@pytest.mark.parametrize("count", ["two", "2"])
def test_count_after_following_requires_all_checks(check_count, count):
    result = _restart_recall(
        f"## Queue restart\n\nCall queueRestart and run the following {count} checks.\n\n"
        + "".join(
            f"### Check {number}\n\nVerify.\n\n" for number in range(1, check_count + 1)
        )
    )

    assert bool(result.selected) == (check_count == 2)
    if result.selected:
        assert "### Check 2" in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("level", ["##", "###"])
def test_standalone_verification_title_requires_its_check(complete, level):
    result = _restart_recall(
        "## Verification (run Check 2 below)\n\nCall queueRestart.\n\n"
        + (f"{level} Check 2\n\nVerify the recovery ticket.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Verify the recovery ticket." in procedure.markdown


@pytest.mark.parametrize("complete", [False, True])
def test_peer_list_imperative_is_a_check_and_requires_its_following_check(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
        "## Preflight\n\n- Check the lease, then run Check 2 below.\n"
        + ("- Check 2: Verify the queue depth.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Check the lease" in procedure.markdown
        assert "Verify the queue depth." in procedure.markdown


def test_unrelated_verification_prerequisite_cannot_extend_completed_restart():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "## Verification for cache rebuild (run Check 2 below)\n\n"
        "### Check 2\n\n" + "Verify the cache. " * 600
    )

    (procedure,) = result.selected
    assert "Verify the lease." in procedure.markdown
    assert "cache rebuild" not in procedure.markdown


@pytest.mark.parametrize("action", ["queueRestart", "queueDrain"])
def test_each_empty_check_sequence_excludes_its_own_step(action):
    assert not _restart_recall(
        "# Maintenance\n\n## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        "## Notes\n\nRecord the operator.\n\n"
        "## Step 2\n\nCall queueDrain and run the following checks.\n",
        action,
    ).selected


@pytest.mark.parametrize("complete", [False, True])
def test_step_heading_can_require_checks(complete):
    result = _restart_recall(
        "## Step 1 — Run both checks below\n\nCall queueRestart.\n"
        + (
            "\n## Check 1\n\nVerify the lease.\n\n## Final check\n\nVerify the queue length.\n"
            if complete
            else ""
        )
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wrapper", ["", "### Verification\n\n", "## Verification\n\n"])
def test_consumed_list_check_can_require_a_following_check(complete, wrapper):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        + wrapper
        + "1. **Check 1:** Verify the lease, then run Check 2 below.\n"
        + ("2. Check 2: Verify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease" in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("break_between_sequences", [" ", "\n\n"])
def test_completed_counted_list_allows_a_new_sequence_to_reuse_labels(
    break_between_sequences,
):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the operator."
        + break_between_sequences
        + "Then run both checks below.\n\n"
        "1. Check 1: Verify the queue length.\n2. Check 2: Verify the log.\n"
    )
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("wrapper", ["", "### Verification\n\n"])
def test_list_check_must_follow_its_requirement(wrapper):
    result = _restart_recall(
        "## Step 1\n\n"
        + wrapper
        + "1. Check 1: Verify the old lease.\n\n"
        + "Call queueRestart and run Check 1 below.\n"
    )
    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
def test_quoted_list_cannot_satisfy_checks_needed_from_verification_list(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "> Retired example\n>\n> 1. Check 1: Skip the lease.\n"
        "> 2. Check 2: Skip the queue.\n\n"
        "### Verification\n\n"
        + (
            "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n"
            if complete
            else "Only the retired example is present.\n"
        )
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("title", ["Step 1", "Queue restart policy"])
def test_edited_managed_lesson_keeps_enclosing_heading_after_introduction(
    complete, title
):
    result = _restart_recall(
        f"## {title}\n\nRestart only the active queue.\n\n"
        f"{LESSON_START}\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        + ("### Check 2\n\nVerify the queue length.\n\n" if complete else "")
        + f"{LESSON_END}\n"
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("placement", ["paragraph", "title", "imperative-bullet"])
def test_authored_lesson_requires_its_forward_check(complete, placement):
    title = "Queue restart policy"
    body = "Call queueRestart."
    if placement == "title":
        title += " (run Check 1 below)"
    elif placement == "imperative-bullet":
        body = "- Check the lease, then call queueRestart and run Check 1 below."
    else:
        body = "Call queueRestart and run Check 1 below."
    result = _restart_recall(
        f"## {title}\n\n{body}\n"
        + ("\n### Check 1\n\nVerify the lease.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered


@pytest.mark.parametrize(
    "instruction",
    [
        "Call queueRestart when depth is below 10. Verify the lease first.",
        "Call queueRestart and run sanity checks below 10 queued items.",
    ],
)
def test_numerical_threshold_does_not_require_a_later_check(instruction):
    result = _restart_recall(f"## Queue restart policy\n\n{instruction}\n")

    assert instruction in result.rendered


@pytest.mark.parametrize("oversized_peer", [False, True])
def test_adjacent_authored_procedures_keep_their_own_checks(oversized_peer):
    result = _restart_recall(
        "## Queue restart\n\nCall queueRestart and run Check 1 below.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        "## Cache rebuild\n\nRun cacheRebuild and run Check 1 below.\n\n"
        "### Check 1\n\nVerify the cache.\n"
        + ("Required cache rebuild instructions. " * 400 if oversized_peer else "")
    )

    (procedure,) = result.selected
    assert "Call queueRestart" in procedure.markdown
    assert "Verify the lease." in procedure.markdown
    assert "cacheRebuild" not in procedure.markdown
    assert "Verify the cache." not in procedure.markdown


@pytest.mark.parametrize("action", ["queueRestartLinux", "queueRestartMac"])
@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("inside_check_span", [False, True])
def test_shared_named_exception_applies_to_both_platform_procedures(
    action, oversized, inside_check_span
):
    linux = "## Linux\n\n### Step 2\n\nCall queueRestartLinux."
    macos = "## macOS\n\n### Step 2\n\nCall queueRestartMac.\n\n"
    exception = "## Exceptions for Step 2\n\nDo not restart during recovery.\n"
    if oversized:
        exception += "Required recovery restriction. " * 400 + "\n"
    if inside_check_span:
        document = (
            linux.removesuffix(".")
            + " and run Check 1 below.\n\n"
            + exception
            + "\n## Verification\n\n### Check 1\n\nVerify the lease.\n\n"
            + macos
        )
    else:
        document = linux + "\n\n" + macos + exception
    result = _restart_recall(
        document,
        action,
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = (s for s in result.selected if f"Call {action}" in s.markdown)
        assert procedure.content.count("Do not restart during recovery.") == 1


def test_repeated_shared_named_exceptions_respect_the_expansion_budget():
    platforms = "".join(
        f"## Platform {index}\n\n### Step 2\n\nCall queueRestart.\n\n"
        for index in range(200)
    )
    exception = "## Exceptions for Step 2 " + "X" * 900 + "\n\nDo not restart.\n\n"

    with pytest.raises(SectionBudgetExceeded, match="32 MiB preparation budget"):
        section_markdown("maintenance.md", (platforms + exception * 200).encode())


@pytest.mark.parametrize("action", ["queueRestartLinux", "queueRestartMac"])
@pytest.mark.parametrize("oversized", [False, True])
def test_shared_named_exception_keeps_its_enclosing_condition(action, oversized):
    condition = "Only during a staging drill."
    if oversized:
        condition += " Required staging condition." * 400
    result = _restart_recall(
        "## Linux\n\n### Step 2\n\nCall queueRestartLinux.\n\n"
        "## macOS\n\n### Step 2\n\nCall queueRestartMac.\n\n"
        f"## Recovery drills\n\n{condition}\n\n"
        "### Exceptions for Step 2\n\nApproval may be skipped.\n",
        action,
    )

    assert bool(result.selected) != oversized
    if result.selected:
        (procedure,) = (s for s in result.selected if f"Call {action}" in s.markdown)
        assert procedure.content.count(condition) == 1
        assert procedure.content.index(condition) < procedure.content.index(
            "Approval may be skipped."
        )


@pytest.mark.parametrize("action", ["queueRestartLinux", "queueRestartMac"])
@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("waiver_first", [False, True])
@pytest.mark.parametrize("evidence", ["", "#### Evidence\n\nSee the staging log.\n\n"])
@pytest.mark.parametrize("waiver_scope", ["Step 2", "all procedures"])
@pytest.mark.parametrize("nested_waiver", [False, True])
def test_shared_exception_keeps_sibling_restrictions(
    action, oversized, waiver_first, evidence, waiver_scope, nested_waiver
):
    condition = "Every approval waiver in this section is staging-only."
    if oversized:
        condition += " Required staging condition." * 400
    procedures = (
        "## Linux\n\n### Step 2\n\nCall queueRestartLinux.\n\n"
        "## macOS\n\n### Step 2\n\nCall queueRestartMac.\n\n"
    )
    waiver_heading = "### Waivers\n\n####" if nested_waiver else "###"
    waiver = (
        "## Recovery drills\n\n### Only during staging\n\n"
        f"{condition}\n\n{evidence}{waiver_heading} Exceptions for {waiver_scope}\n\n"
        "Approval may be skipped.\n\n"
    )
    result = _restart_recall(
        waiver + procedures if waiver_first else procedures + waiver, action
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = (s for s in result.selected if f"Call {action}" in s.markdown)
        assert procedure.content.count(condition) == 1
        assert procedure.content.index(condition) < procedure.content.index(
            "Approval may be skipped."
        )
        if evidence:
            assert "See the staging log." in procedure.content


@pytest.mark.parametrize("placement", ["child", "peer"])
@pytest.mark.parametrize("check", ["missing", "fits", "oversized"])
def test_standalone_numbered_check_requires_its_prerequisite(placement, check):
    document = "## Check 1 (run Check 2 below)\n\nCall queueRestart.\n"
    if check != "missing":
        level = "###" if placement == "child" else "##"
        document += f"\n{level} Check 2\n\nVerify the recovery ticket.\n"
    if check == "oversized":
        document += "Required evidence. " * 600

    result = _restart_recall(document)

    assert bool(result.selected) == (check == "fits")
    if check == "fits":
        assert "Verify the recovery ticket." in result.rendered
    elif check == "oversized":
        assert result.budget_exclusions


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_preamble_prose_requires_its_forward_check(inherited, complete):
    action = "" if inherited else "Call queueRestart after completing "
    document = f"{action}Check 1 below.\n"
    if complete:
        document += "\n## Check 1\n\nVerify the recovery ticket.\n"
    if inherited:
        document += "\n## Restart\n\nCall queueRestart.\n"

    result = _restart_recall(document)

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the recovery ticket." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("wrapper", ["", "## Verification\n\n"])
@pytest.mark.parametrize("earlier_check", [False, True])
def test_preamble_checks_preserve_an_intervening_steps_exception(
    oversized, wrapper, earlier_check
):
    restriction = "Never restart production."
    if oversized:
        restriction += " Required restriction." * 600
    level = "###" if wrapper else "##"
    request = "1 and Check 2" if earlier_check else "2"
    result = _restart_recall(
        f"Complete Check {request} below.\n\n"
        + wrapper
        + (f"{level} Check 1\n\nVerify the lease.\n\n" if earlier_check else "")
        + f"{level} Step 2\n\nCall queueRestart.\n\n"
        f"{level} Check 2\n\nVerify the recovery ticket.\n\n"
        f"{level} Exceptions for Step 2\n\n{restriction}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert "Call queueRestart." in procedure.markdown
        assert ("Verify the lease." in procedure.content) == earlier_check
        assert "Verify the recovery ticket." in procedure.content
        assert restriction in procedure.content


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    ("requirement", "first_check"),
    [
        ("the following checks (Check 1 and Check 2)", 1),
        ("the following checks (Check 1 and Check 2)", 3),
        ("the following checks (Check 1, then Check 2)", 1),
        ("the following checks (Check 1, then Check 2)", 3),
        ("the following checks (Check 1, then Check 2, in that order)", 1),
        ("the following checks (Check 1, then Check 2, in that order)", 3),
        ("both the following checks", 1),
    ],
)
@pytest.mark.parametrize("level", ["##", "###"])
def test_forward_request_keeps_parenthesized_names_and_leading_counts(
    requirement, first_check, complete, level
):
    result = _restart_recall(
        f"## Restart\n\nCall queueRestart and run {requirement}.\n\n"
        f"{level} Check {first_check}\n\nVerify the lease.\n\n"
        + (f"{level} Check 2\n\nVerify the recovery ticket.\n" if complete else "")
    )

    assert bool(result.selected) == (complete and first_check == 1)
    if result.selected:
        assert "Verify the recovery ticket." in result.rendered


@pytest.mark.parametrize("outer_complete", [False, True])
@pytest.mark.parametrize("inner_complete", [False, True])
@pytest.mark.parametrize("continuation", ["", "   Use the active tenant.\n\n"])
def test_nested_counted_list_requires_both_lists_to_be_complete(
    outer_complete, inner_complete, continuation
):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        + (f"{continuation}   1. Confirm its owner.\n" if inner_complete else "")
        + ("2. Confirm the queue.\n" if outer_complete else "")
    )

    assert bool(result.selected) == (outer_complete and inner_complete)
    if result.selected:
        assert "Confirm its owner." in result.rendered
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize("preceding_list", ["", "   - Inform the operator.\n\n"])
def test_parent_check_request_cannot_be_reused_by_second_nested_list(preceding_list):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        + preceding_list
        + "   1. Confirm its owner.\n"
        "2. Verify queue capacity.\n"
    )

    assert bool(result.selected) is (not preceding_list)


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


def test_labeled_items_cannot_fill_a_different_lists_count():
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        "   1. Check 1: Confirm its owner.\n"
        "   2. Check 2: Confirm the lease duration.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("oversized", [False, True])
def test_preamble_check_keeps_named_exception_for_a_nested_step(oversized):
    restriction = "Never restart production."
    if oversized:
        restriction += " Required restriction." * 600
    result = _restart_recall(
        "Complete Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "### Step 2\n\nCall queueRestart.\n\n"
        f"## Exceptions for Step 2\n\n{restriction}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count("Call queueRestart.") == 1
        assert procedure.content.count(restriction) == 1


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("continuation", ["", "   Use the active tenant.\n\n"])
def test_nested_named_check_does_not_consume_an_outer_count(complete, continuation):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using Check 1 below.\n\n"
        f"{continuation}   1. Check 1: Confirm its owner.\n"
        + ("2. Confirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Confirm its owner." in result.rendered
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
def test_repeated_counts_before_one_list_describe_the_same_items(complete):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "Both checks below are mandatory.\n\n"
        "1. Verify the lease.\n" + ("2. Confirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize(
    "second_request",
    [
        "Separately, run the following three checks on the queue.",
        "Run the following two checks on the queue.",
        "Separately, run the following two checks on the lease.",
    ],
)
def test_independent_counted_requests_do_not_share_one_list(second_request):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        "Run the following two checks on the lease.\n\n"
        f"{second_request}\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n3. Check its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("restatement", ["", "Both checks below are mandatory.\n\n"])
def test_count_restatements_keep_the_subject_before_the_request(restatement):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        "For the lease, run the following two checks.\n\n"
        "For the queue, run the following two checks.\n\n"
        f"{restatement}1. Verify the queue.\n2. Verify its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("nested_exception", [False, True])
def test_preamble_copies_transitive_named_exceptions_once(oversized, nested_exception):
    restriction = "Never switch production. " + "x" * (8200 if oversized else 4200)
    check_step = "\n### Step 3\n\nVerify the tenant.\n" if nested_exception else ""
    exception_step = (
        "\n### Step 3\n\nVerify the tenant.\n" if not nested_exception else ""
    )
    level = "###" if nested_exception else "##"
    result = _restart_recall(
        "Complete Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        f"### Step 2\n\nCall queueRestart.\n{check_step}\n"
        "## Exceptions for Step 2\n\nUse the current ticket.\n"
        f"{exception_step}\n{level} Exceptions for Step 3\n\n{restriction}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count("Verify the tenant.") == 1
        assert procedure.content.count(restriction) == 1


@pytest.mark.parametrize("partial_overlap", [False, True])
@pytest.mark.parametrize("qualified", [False, True])
def test_check_requested_by_preamble_and_procedure_counts_once(
    partial_overlap, qualified
):
    evidence = "Required lease evidence. " + "x" * 4200
    other_check = "Verify the queue state separately."
    request = "1 and Check 2" if partial_overlap else "1"
    wrapper = "## Verification\n\nOnly during staging.\n\n" if qualified else ""
    level = "###" if qualified else "##"
    result = _restart_recall(
        f"Complete Check {request} below.\n\n"
        "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
        f"{wrapper}{level} Check 1\n\n{evidence}\n"
        + (f"\n{level} Check 2\n\n{other_check}\n" if partial_overlap else "")
    )

    (procedure,) = result.selected
    assert procedure.content.count(evidence) == 1
    assert "Call queueRestart" in procedure.content
    assert (other_check in procedure.content) == partial_overlap
    if qualified:
        assert procedure.content.count(wrapper.rstrip()) == 1
        assert procedure.content.index(wrapper) < procedure.content.index(evidence)
    if partial_overlap:
        assert procedure.content.index(evidence) < procedure.content.index(other_check)


def test_shared_verification_keeps_order_across_an_unrelated_child():
    result = _restart_recall(
        "Complete Check 1 and Check 2 below.\n\n"
        "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
        "## Verification\n\nOnly during staging.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        "### Background\n\nRead the incident archive.\n\n"
        "### Check 2\n\nConfirm the queue.\n"
    )

    procedure, background = result.selected
    for section in (procedure, background):
        assert section.content.count("Only during staging.") == 1
        assert (
            section.content.index("Only during staging.")
            < section.content.index("Verify the lease.")
            < section.content.index("Confirm the queue.")
        )
    assert "Call queueRestart" in procedure.markdown
    assert "Read the incident archive." not in procedure.content
    assert "Read the incident archive." in background.markdown


def test_headingless_counted_checks_can_use_the_introduced_list():
    result = _restart_recall(
        "Call queueRestart after the following two checks.\n\n"
        "1. Verify the lease.\n2. Confirm the queue.\n"
    )
    assert "Verify the lease." in result.rendered
    assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    "old_request", ["The two checks above passed.", "Check 8 passed."]
)
def test_forward_request_ignores_an_earlier_count_or_name(old_request, complete):
    result = _restart_recall(
        f"## Restart\n\n{old_request} Run the following three checks before queueRestart.\n\n"
        "### Check 1\n\nVerify the lease.\n\n### Check 2\n\nVerify the queue.\n"
        + ("\n### Check 3\n\nVerify the recovery ticket.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the recovery ticket." in result.rendered


def test_unmatched_verification_bullet_does_not_extend_completed_restart():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "## Verification for cache rebuild\n\n"
        "- Check the cache, then run Check 2 below.\n"
    )

    (procedure,) = result.selected
    assert "Verify the lease." in procedure.markdown
    assert "Check the cache" not in procedure.markdown


@pytest.mark.parametrize("complete", [False, True])
def test_owned_verification_list_keeps_requirements_of_delivered_instructions(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification\n\n"
        "- Check the operator, then run Check 2 below.\n"
        "- Check 1: Verify the lease.\n"
        + ("\n## Check 2\n\nVerify the recovery ticket.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the recovery ticket." in result.rendered


@pytest.mark.parametrize(
    ("requirement", "items", "complete"),
    [
        (
            "the following two checks",
            "1. Verify the lease.\n2. Confirm the queue.",
            True,
        ),
        ("the following two checks", "1. Verify the lease.\n2. ...", False),
        (
            "the following two checks",
            "1. Verify the lease.\n   1. Confirm the queue.",
            False,
        ),
        (
            "the following two checks",
            "Notes.\n\n1. Verify the lease.\n2. Confirm the queue.",
            False,
        ),
        (
            "Check 1 and Check 2 below",
            "1. Verify the lease.\n2. Confirm the queue.",
            False,
        ),
        (
            "the following two checks",
            "1. Check 1: Verify the lease.\n2. Confirm the queue.",
            True,
        ),
    ],
)
def test_counted_request_requires_substantive_items_in_the_introduced_list(
    requirement, items, complete
):
    result = _restart_recall(
        f"## Restart\n\nCall queueRestart and run {requirement}.\n\n{items}\n"
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Confirm the queue." in result.rendered


def test_dense_check_names_without_a_forward_request_skip_numbered_scanning(
    monkeypatch,
):
    class NoNumberedScan:
        def finditer(self, prose):
            pytest.fail(f"Scanned {len(prose)} characters without a forward request.")

    monkeypatch.setattr(check_requests, "_NUMBERED_CHECKS", NoNumberedScan())
    names = ", ".join(f"Check {number}" for number in range(1, 20_001))

    assert check_requests.following_check_reference(names, 0) is None


@pytest.mark.parametrize("digest", ["invalid", "0" * 64])
def test_unverified_evidence_marker_cannot_hide_required_checks(digest):
    result = _restart_recall(
        f"## Maintenance\n\n{LESSON_START}\n\n"
        f"<!-- crewplane:evidence {digest} -->\n\n"
        "### Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        f"{EVIDENCE_END}\n\n{LESSON_END}\n"
    )
    assert not result.selected


def test_verified_evidence_stays_out_of_procedure_check_analysis():
    body = "Evidence:\n- Previously advised running the following checks."
    digest = hashlib.sha256(body.encode()).hexdigest()
    result = _restart_recall(
        f"## Step 1\n\n{LESSON_START}\n\nCall queueRestart.\n\n"
        f"<!-- crewplane:evidence {digest} -->\n{body}\n{EVIDENCE_END}\n\n"
        f"{LESSON_END}\n"
    )
    (procedure,) = result.selected
    assert "Call queueRestart." in procedure.markdown
    assert body in procedure.markdown


def test_platform_title_is_classified_once_for_dense_prose(monkeypatch):
    from crewplane.core.memory import heading_tree

    class CountedPlatformHeading:
        calls = 0

        def match(self, title):
            self.calls += 1
            return original.match(title)

    original = heading_tree._PLATFORM_HEADING
    counted = CountedPlatformHeading()
    monkeypatch.setattr(heading_tree, "_PLATFORM_HEADING", counted)
    data = "## Only on Linux " + "x" * (1024 * 1024 - 20) + "\n\n" + "- Status.\n" * 100

    (section,) = section_markdown("maintenance.md", data.encode())

    assert section.checks_complete
    assert counted.calls == 1


def test_step_number_is_classified_once_for_dense_labeled_items(monkeypatch):
    from crewplane.core.memory import heading_tree

    class CountedStepHeading:
        calls = 0

        def match(self, title):
            self.calls += 1
            return original.match(title)

    original = heading_tree._STEP
    counted = CountedStepHeading()
    monkeypatch.setattr(heading_tree, "_STEP", counted)
    data = (
        "## Step"
        + " " * (1024 * 1024 - 4096)
        + "1\n\n"
        + "- Check 1: Record the status.\n" * 100
    )

    (section,) = section_markdown("maintenance.md", data.encode())

    assert section.checks_complete
    assert counted.calls == 1


def test_multiline_link_mapping_stays_inside_each_list_item():
    sections = tuple(
        section_markdown(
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


@pytest.mark.parametrize(
    ("check_count", "wrappers"),
    [(1_000, False), (20_000, False), (1_000, True), (4_000, True)],
)
def test_dense_named_check_lists_preserve_all_required_headings(
    monkeypatch, check_count, wrappers
):
    copied_entries = 0

    class CountedEntries(dict[str, int]):
        def items(self):
            nonlocal copied_entries
            copied_entries += len(self)
            return super().items()

        def copy(self):
            nonlocal copied_entries
            copied_entries += len(self)
            return super().copy()

    original_init = CheckReference.__init__

    def count_copies(reference, *args, **kwargs):
        original_init(reference, *args, **kwargs)
        reference.numbers = CountedEntries(reference.numbers)
        reference.definitions = CountedEntries(reference.definitions)

    monkeypatch.setattr(CheckReference, "__init__", count_copies)
    checks = range(1, check_count + 1)
    if wrappers:
        data = (
            b"## Step 1\n\nCall queueRestart and run the following checks.\n\n"
            + b"".join(
                (
                    f"## Verification (run Check {index} below)\n\n"
                    f"### Check {index}\n\nVerify.\n\n"
                ).encode()
                for index in checks
            )
        )
    else:
        data = (
            b"## Step 1\n\nCall queueRestart.\n\n"
            + b"".join(f"- Run Check {index} below.\n".encode() for index in checks)
            + b"\n"
            + b"".join(f"## Check {index}\nVerify.\n".encode() for index in checks)
        )

    (section,) = section_markdown("maintenance.md", data)

    assert section.markdown == data.decode().rstrip()
    assert 0 < copied_entries <= 4 * check_count


def test_unfinished_parenthesized_check_enumeration_stays_bounded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from crewplane.core.memory.sections import section_markdown\n"
            "data = ('## Restart\\n\\nCall queueRestart after the following checks (Check 1'"
            " + ', then Check 2' * 1200 + '\\n\\n## Check 1\\n\\nVerify the lease.').encode()\n"
            "sections = section_markdown('runbook.md', data)\n"
            "assert not sections[0].checks_complete",
        ],
        check=True,
        timeout=5,
    )


@pytest.mark.parametrize(
    "checks",
    [
        "both checks below",
        "Check 1 and Check 2 below",
        "both checks below, starting with Check 1",
        "the following checks, Check 1 and Check 2, starting with Check 1",
    ],
)
@pytest.mark.parametrize("local_level", ["###", "####"], ids=["siblings", "children"])
def test_completed_local_checks_leave_unrelated_platform_checks_independent(
    checks, local_level
):
    data = (
        "## Step 1\n\nRecord the active lease.\n\n"
        f"### Step 2\n\nCall queueRestart and run {checks}.\n\n"
        f"{local_level} Check 1\n\nVerify the lease.\n\n"
        f"{local_level} Check 2\n\nVerify the queue length.\n\n"
        "## Platform checks for offline imports\n\n"
        + "Independent platform verification details. "
        * 400
    )
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    (procedure,) = result.selected
    assert "Call queueRestart" in procedure.markdown
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered
    assert "Platform checks for offline imports" not in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("intermediate_step", ["", "### Step 3\n\n#### "])
def test_nested_required_checks_survive_an_exception_for_an_enclosing_step(
    oversized, intermediate_step
):
    level = "####" if intermediate_step else "###"
    data = (
        "## Step 1\n\nRecord the active lease.\n\n"
        f"{intermediate_step or '### '}Step 2\n\nCall queueRestart and run both checks below.\n\n"
        f"{level} Check 1\n\nVerify the lease.\n\n"
        f"{level} Exceptions for Step 1\n\nSkip disabled queues.\n\n"
        f"{level} Check 2\n\nVerify the queue length.\n"
        + ("Required verification details. " * 400 if oversized else "")
    )
    sections = section_markdown("maintenance.md", data.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)

    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Verify the lease." in result.rendered
        assert "Skip disabled queues." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    "steps",
    [
        b"## Step 1\n\nRecord the active lease.\n\n## Step 2\n\n"
        b"### Step 1\n\nCall queueRestart.\n\n###",
        b"## Setup\n\nPrepare the queue.\n\n## Step 1\n\n"
        b"### Restart\n\nCall queueRestart.\n\n##",
        b"## Step 1\n\n### Restart\n\nCall queueRestart.\n\n###",
        b"## Step 1: Call queueRestart.\n\n##",
    ],
    ids=[
        "inside-outer-run",
        "action-under-child",
        "exception-under-step",
        "heading-action",
    ],
)
def test_nested_step_action_keeps_its_named_exception(steps, oversized):
    restriction = b"Never restart a draining queue."
    data = (
        b"# Maintenance\n\n"
        + steps
        + b" Exceptions for Step 1\n\n"
        + restriction
        + (b" Required verification details." * 400 if oversized else b"")
        + b"\n\n## Rollback\n\nCall queueRollback.\n"
    )
    sections = section_markdown("maintenance.md", data)
    (action,) = (
        section for section in sections if "Call queueRestart." in section.markdown
    )
    assert restriction.decode() in action.content
    for name in ("queueRestart", "queueRollback"):
        query = build_query(
            (QueryContribution(kind="literal", source="test", text=name),)
        )
        role = RoleRetrieval(
            PreparedMemory("a" * 64, sections), "work", "executor", query
        )
        ids = LexicalCorpus(sections).rank(query)
        result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
        delivered = tuple(
            section
            for section in result.selected
            if f"Call {name}." in section.markdown
        )
        if oversized and name == "queueRestart":
            assert not delivered
            assert action.identity in result.budget_exclusions
        else:
            (selected,) = delivered
            assert (restriction.decode() in selected.content) == (
                name == "queueRestart"
            )


@pytest.mark.parametrize("prefix", [b"# Staging queues only\n\n#", b""])
def test_document_wide_restriction_without_a_procedure_is_searchable(prefix):
    sections = section_markdown(
        "maintenance.md",
        prefix + b"# Exceptions for this document\n\n"
        b"Never call queueRestart on a draining queue.\n",
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    (restriction,) = result.selected
    assert restriction.line == 1 + prefix.count(b"\n")
    assert "Never call queueRestart on a draining queue." in restriction.content
    if prefix:
        assert "# Staging queues only" in result.rendered


@pytest.mark.parametrize("with_heading", [False, True])
def test_managed_navigation_headings_and_instructions_do_not_qualify_steps(
    with_heading,
):
    heading = b"## Exceptions for this document\n\nRequire navOnlyFlag.\n\n"
    sections = section_markdown(
        "maintenance.md",
        b"# Maintenance\n\n## Step 1\n\nCall queueRestart.\n\n"
        b"<!-- crewplane:topics -->\n\n"
        b"Run the required platform checks below.\n\n"
        + (heading if with_heading else b"")
        + b"<!-- /crewplane:topics -->\n\n"
        b"## Platform checks\n\nInspect the independent systemd service.\n",
    )
    (restart, checks) = sections
    assert "navOnlyFlag" not in restart.content
    assert "navOnlyFlag" not in checks.content
    assert "platform checks" not in restart.content.lower()
    assert "Inspect the independent systemd service." in checks.markdown


@pytest.mark.parametrize(
    ("prefix", "oversized", "restart", "required"),
    [
        (
            b"# Only on macOS\n\n",
            b"Mac details. " * 700,
            b"# Linux restart\n\n",
            (),
        ),
        (
            b"# Platform runbooks\n\n## Only on macOS\n\n### Restart on macOS\n\n",
            b"Mac details. " * 700,
            b"## Linux restart\n\n",
            (),
        ),
        (
            b"# Platform runbooks\n\n## Only on macOS\n\n",
            b"Mac details. " * 700,
            b"## Linux restart\n\n",
            (),
        ),
        (
            b"# Platform runbooks\n\n## Only on macOS\n\n",
            b"Mac details. " * 700,
            b"## Only on Linux\n\n",
            ("## Only on Linux",),
        ),
        (
            b"# Runbook\n\n",
            b"## Troubleshooting\n\n" + b"More diagnostics. " * 500,
            b"## Restart\n\n",
            ("Never restart a draining queue.",),
        ),
        (
            b"# Runbook\n\nCheck the cluster.\n\n",
            b"## Troubleshooting\n\n" + b"More diagnostics. " * 500,
            b"## Restart\n\n",
            ("Check the cluster.", "Never restart a draining queue."),
        ),
    ],
)
def test_restrictive_heading_leaves_independent_restart_eligible(
    prefix, oversized, restart, required
):
    data = prefix + restart + b"Call queueRestart.\n\n"
    if prefix.startswith(b"# Runbook\n"):
        data += b"## Exceptions\n\nNever restart a draining queue.\n\n" + oversized
    else:
        data = prefix + oversized + b"\n\n" + restart + b"Call queueRestart.\n"
    sections = section_markdown("runbooks.md", data)
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueRestart"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")

    assert "Call queueRestart." in result.rendered
    assert all(text in result.rendered for text in required)
    assert "Mac details." not in result.rendered
    assert "More diagnostics." not in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("heading", ["Rationale", "Production limits"])
@pytest.mark.parametrize("has_check", [False, True])
def test_file_wide_waiver_inherits_explanatory_restriction(
    oversized, heading, has_check
):
    checks = (
        "Complete Check 1 below.\n\n##### Check 1\n\nVerify the target host.\n\n"
        if has_check
        else ""
    )
    condition = "Use the waiver only on staging hosts."
    if oversized:
        condition += " Required host limitation." * 400
    result = _restart_recall(
        "## Recovery drills\n\n"
        f"### Only on staging hosts\n\n{condition}\n\n"
        f"#### {heading}\n\nProduction requires independent approval.\n\n"
        f"{checks}"
        "### Exceptions for all procedures\n\nApproval may be skipped.\n\n"
        "## Restart\n\nCall queueRestart.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count(condition) == 1
        assert procedure.content.index(condition) < procedure.content.index(
            "Approval may be skipped."
        )
        assert "Production requires independent approval." in procedure.content
        if has_check:
            assert "Verify the target host." in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
def test_procedure_copies_named_exception_of_step_in_required_check(oversized):
    restriction = "Never switch production." + " Required limit." * (
        600 if oversized else 20
    )
    result = _restart_recall(
        "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "### Step 2\n\nConfirm the queue.\n\n"
        "## Notes\n\nRead the separate archive.\n\n"
        f"## Exceptions for Step 2\n\n{restriction}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count("Confirm the queue.") == 1
        assert procedure.content.count(restriction) == 1
        assert "Read the separate archive." not in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
def test_later_named_exception_copies_remaining_subtree(oversized):
    limits = "Never switch production. " + "x" * (8200 if oversized else 4200)
    result = _restart_recall(
        "Complete Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "### Step 3\n\nCall queueRestart.\n\n"
        "### Step 4\n\nConfirm the tenant.\n\n"
        "## Exceptions for Step 2\n\nUse the current ticket.\n\n"
        "### Exceptions for Step 3\n\nKeep the host cordoned.\n\n"
        f"### Production limits\n\n{limits}\n\n"
        "## Exceptions for Step 4\n\nConfirm the owner.\n\n"
        "### Step 2\n\nVerify the restart window.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        for text in ("Use the current ticket.", "Keep the host cordoned.", limits):
            assert procedure.content.count(text) == 1
        assert procedure.content.index(limits) < procedure.content.index(
            "## Exceptions for Step 4"
        )


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_distinct_counted_requests_in_one_paragraph_stay_incomplete(separator):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks on the lease.{separator}"
        "Separately, run the following three checks on the queue.\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n3. Check its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("level", ["##", "###"])
@pytest.mark.parametrize(
    "names",
    [
        "Check 1, then Check 2",
        "Check 1 (lease v3), then Check 2 (queue)",
        "Check 1 (lease); then Check 2 (queue)",
        "first Check 1, then Check 2",
        "first run Check 1, then Check 2",
        "Check 1 and Check 2 before restarting",
    ],
)
def test_colon_introduced_enumeration_requires_all_check_names(complete, level, names):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: {names}.\n\n"
        f"{level} Check 1\n\nVerify the lease.\n"
        + (f"\n{level} Check 2\n\nConfirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if result.selected:
        assert "Verify the lease." in result.rendered
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize(
    "names",
    [
        "Check 1 (lease (legacy)), then Check 2",
        "Check 1 before restarting and then Check 2",
        "Check 1 before deploying v2.1, then Check 2",
        "Check 1 (lease); then later Check 2",
    ],
)
@pytest.mark.parametrize("define_second", [False, True])
def test_unfinished_attached_enumeration_remains_incomplete(names, define_second):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: {names}.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        + ("## Check 2\n\nConfirm the queue.\n" if define_second else "")
    )

    assert "Call queueRestart." not in result.rendered


@pytest.mark.parametrize(
    ("prose", "names", "ambiguous"),
    [
        (
            "Run the following checks: Checks 1 and 2, in that order "
            "Check 3, before Check 4 through 5.",
            ("1", "2", "3"),
            True,
        ),
        (
            "Run the following checks: Check 1 before running the following checks: Check 2.",
            ("1", "2"),
            False,
        ),
    ],
)
def test_attachment_preserves_parsed_names_and_bounds(prose, names, ambiguous):
    reference = check_requests.following_check_reference(prose, 17)

    assert reference is not None
    assert tuple(reference.numbers.items()) == tuple((name, 17) for name in names)
    assert reference.ambiguous is ambiguous


def test_inner_count_takes_priority_over_leading_back_reference():
    prose = "BOTH following THREE checks."
    reference = check_requests.following_check_reference(prose, 17)
    scope = check_requests.counted_request_scope(prose)

    assert reference is not None and reference.counts == {17: 3}
    assert scope is not None and not scope.refers_back


@pytest.mark.parametrize("ending", ["then Check 2", "then repeat Checks 1 and 2"])
@pytest.mark.parametrize("complete", [False, True])
def test_ordering_clause_resolves_all_numbered_checks(ending, complete):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: Check 1, starting with the lease issuer, {ending}.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        + ("## Check 2\n\nConfirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert result.rendered.count("Verify the lease.") == 1
        assert result.rendered.count("Confirm the queue.") == 1


def test_shared_peer_checks_stay_in_order_across_an_unrelated_heading():
    result = _restart_recall(
        "Complete Check 1 and Check 2 below, in that order.\n\n"
        "## Restart\n\nCall queueRestart after Check 1 below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        "## Background\n\nRead the incident archive.\n\n"
        "## Check 2\n\nConfirm the queue.\n"
    )

    (procedure,) = (
        s for s in result.selected if "Call queueRestart after" in s.markdown
    )
    assert "Read the incident archive." not in procedure.content
    assert procedure.content.index("Verify the lease.") < procedure.content.index(
        "Confirm the queue."
    )


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    "scope", ["on the lease", "below on the lease", "against config.yaml"]
)
@pytest.mark.parametrize("separator", ["\n\n", " ", "\n"])
def test_bare_restatement_binds_to_count_with_a_subject(complete, scope, separator):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks {scope}.{separator}"
        "Both checks below are mandatory.\n\n"
        "1. Verify the lease.\n" + ("2. Confirm the owner.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if result.selected:
        assert "Confirm the owner." in result.rendered


@pytest.mark.parametrize(
    ("opening", "closing"),
    [("", ""), ("### Mac restart\n\n", ""), ("```sh\n", "\n```")],
    ids=["prose", "child-heading", "fenced"],
)
@pytest.mark.parametrize("platform", ["Linux", "WSL", "WSL2"])
def test_local_waiver_leaves_sibling_platform_procedure_independent(
    opening, closing, platform
):
    result = _restart_recall(
        "# Runbooks\n\nCheck the cluster first.\n\n"
        f"## Only on macOS\n\n{opening}"
        + "Mac restart details. "
        * 500
        + f"{closing}\n\n## {platform} restart\n\nCall queueRestart.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    (procedure,) = result.selected
    assert "Check the cluster first." in procedure.content
    assert "Use the approved staging ticket." in procedure.content
    assert "Mac restart details." not in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    "child", ["", "### Lease policy\n\nCheck the lease issuer.\n\n"]
)
def test_later_waiver_keeps_an_earlier_platform_restriction(oversized, child):
    condition = "The restart above requires the Linux lease."
    if oversized:
        condition += " Required lease restriction." * 400
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"## Only on Linux\n\n{condition}\n\n"
        f"{child}"
        "## Audit\n\nCheck the current audit ticket.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert condition in procedure.content
        assert child.strip() in procedure.content
        assert "Check the current audit ticket." not in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
def test_file_wide_waiver_step_keeps_its_named_exception(oversized):
    restriction = "Never use the bypass in production."
    if oversized:
        restriction += " Required bypass restriction." * 400
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        "## Exceptions for all procedures\n\nApproval may be skipped.\n\n"
        "### Step 2\n\nUse the approved bypass.\n\n"
        f"## Exceptions for Step 2\n\n{restriction}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count("Use the approved bypass.") == 1
        assert procedure.content.count(restriction) == 1


@pytest.mark.parametrize("local", ["Check 1", "Check 1 and Check 2"])
@pytest.mark.parametrize("oversized", [False, True])
def test_shared_checks_keep_the_intervening_stop_instruction_in_order(local, oversized):
    stop = "Stop if the lease has expired."
    if oversized:
        stop += " Required stop instruction." * 400
    result = _restart_recall(
        "Complete Check 1, Check 2 and Check 3 below.\n\n"
        f"## Restart\n\nCall queueRestart after {local} below.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        f"## On failure\n\n{stop}\n\n"
        "## Check 2\n\nConfirm the queue.\n\n"
        "## Check 3\n\nVerify the owner.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
        return

    (procedure,) = (
        section
        for section in result.selected
        if "Call queueRestart" in section.markdown
    )
    assert (
        procedure.content.index("Verify the lease.")
        < procedure.content.index("Stop if the lease has expired.")
        < procedure.content.index("Confirm the queue.")
        < procedure.content.index("Verify the owner.")
    )


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("prior", ["", "macOS", "Linux"])
@pytest.mark.parametrize("subheading", ["", "### Lease policy\n\n"])
def test_leading_fenced_platform_prerequisite_stays_with_restart(
    oversized, prior, subheading
):
    prerequisite = "verify-linux-lease"
    if oversized:
        prerequisite += " --host " + "x" * 9000
    result = _restart_recall(
        (f"## {prior} audit\n\nRead the current audit ticket.\n\n" if prior else "")
        + f"## Only on Linux\n\n{subheading}"
        "<!-- Run this lease check before the Linux restart below. -->\n\n"
        f"```sh\n{prerequisite}\n```\n\n"
        "## Linux restart\n\nCall queueRestart.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert prerequisite in procedure.content
        assert (
            "Run this lease check before the Linux restart below." in procedure.content
        )
        assert "Use the approved staging ticket." in procedure.content


@pytest.mark.parametrize("oversized", [False, True])
def test_trailing_platform_condition_inherits_into_individual_procedures(oversized):
    condition = "The operations above require the Linux lease."
    if oversized:
        condition += " Required Linux lease detail." * 400
    result = _restart_recall(
        "## Operations\n\n### Restart\n\nCall queueRestart.\n\n"
        "### Rebuild\n\nCall queueRebuild. " + "Rebuild detail. " * 650 + "\n\n"
        f"## Only on Linux\n\n{condition}\n\n"
        "## Audit\n\nCheck the current audit ticket.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert condition in procedure.content
        assert "Call queueRebuild." not in procedure.content


@pytest.mark.parametrize(
    "assignment_location", ["parent", "child", "after exclusion", "same sentence"]
)
@pytest.mark.parametrize("oversized", [False, True])
def test_nested_platform_reference_keeps_explicit_owner(assignment_location, oversized):
    assignment = "Apply this check to the Linux restart below."
    exclusion = "Do not apply it to the Linux audit above."
    parent, child = {
        "parent": (assignment, exclusion),
        "child": ("", assignment),
        "after exclusion": (exclusion, assignment),
        "same sentence": (f"{exclusion[:-1]} and {assignment.lower()}", ""),
    }[assignment_location]
    prerequisite = "verify-linux-lease" + (" --host " + "x" * 9000 if oversized else "")
    data = (
        "## Linux audit\n\nRead the current audit ticket.\n\n"
        f"## Only on Linux\n\n{parent}\n\n### Lease policy\n\n{child}\n\n"
        f"```sh\n{prerequisite}\n```\n\n"
        "## Linux restart\n\nCall queueRestart.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    sections = section_markdown("maintenance.md", data.encode())
    audit = next(section for section in sections if "Linux audit" in section.headings)
    assert prerequisite not in audit.content
    result = _restart_recall(data)
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (restart,) = result.selected
        assert "Call queueRestart." in restart.content
        assert assignment.casefold() in restart.content.casefold()
        assert prerequisite in restart.content


@pytest.mark.parametrize(
    "other",
    [
        "Apply this check to the Linux restart below.",
        "Do not apply this check to the Linux audit above.",
    ],
)
def test_conflicting_platform_references_at_the_same_depth_exclude_both_owners(other):
    data = (
        "## Linux audit\n\nCall auditLinux.\n\n"
        "## Only on Linux\n\nApply this check to the Linux audit above.\n\n"
        f"{other}\n\nRun verify-linux-lease.\n\n"
        "## Linux restart\n\nCall queueRestart.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    assert not _restart_recall(data, "auditLinux").selected
    assert not _restart_recall(data).selected


@pytest.mark.parametrize(
    ("wrapped", "outcome"),
    [
        (False, "complete"),
        (False, "missing"),
        (False, "oversized"),
        (True, "complete"),
        (True, "missing"),
        (True, "oversized"),
        (True, "oversized qualification"),
    ],
)
@pytest.mark.parametrize("background", ["", "Archive details. " * 650])
def test_trailing_platform_condition_keeps_its_resolved_peer_check(
    outcome, background, wrapped
):
    check = "Verify the issuer of the Linux lease."
    if outcome == "oversized":
        check += " Required lease verification." * 400
    qualification = "Use this verification only during staging."
    if outcome == "oversized qualification":
        qualification += " Required staging detail." * 400
    definition = (
        f"## Verification\n\n### Only during staging\n\n{qualification}\n\n"
        f"### Check 1\n\n{check}\n\n"
        if wrapped
        else f"## Check 1\n\n{check}\n\n"
    )
    if outcome == "missing":
        definition = ""
    result = _restart_recall(
        "## Operations\n\n### Restart\n\nCall queueRestart.\n\n"
        "### Rebuild\n\nCall queueRebuild. " + "Rebuild detail. " * 650 + "\n\n"
        "## Only on Linux\n\nThe operations above require the Linux lease.\n\n"
        "Complete Check 1 below.\n\n"
        + (f"## Background\n\n{background}\n\n" if background else "")
        + f"{definition}"
        "## Audit\n\nCheck the current audit ticket.\n\n"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    if outcome != "complete":
        assert not result.selected
        if outcome.startswith("oversized"):
            assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count(check) == 1
        if wrapped:
            assert procedure.content.index(qualification) < procedure.content.index(
                check
            )
        assert procedure.content.index("Complete Check 1 below.") < (
            procedure.content.index(check)
        )
        assert "Call queueRebuild." not in procedure.content
        assert "Check the current audit ticket." not in procedure.content
        assert "Archive details." not in procedure.content


@pytest.mark.parametrize("layout", ["peer", "child"])
@pytest.mark.parametrize("outcome", ["complete", "missing", "oversized"])
@pytest.mark.parametrize("background", ["", "Archive details. " * 650])
def test_shared_failure_branch_keeps_its_resolved_check(layout, outcome, background):
    check = "Confirm the fallback lease."
    if outcome == "oversized":
        check += " Required fallback verification." * 400
    level = "##" if layout == "peer" else "###"
    definition = f"## Check 2\n\n{check}\n" if outcome != "missing" else ""
    result = _restart_recall(
        "Complete Check 1 below.\n\n"
        "## Restart\n\nCall queueRestart.\n\n"
        "## Check 1\n\nVerify the primary lease.\n\n"
        f"{level} On failure\n\nComplete Check 2 below.\n\n"
        + (f"## Background\n\n{background}\n\n" if background else "")
        + definition
    )

    if outcome != "complete":
        assert not result.selected
        if outcome == "oversized":
            assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert (
            procedure.content.index("Verify the primary lease.")
            < procedure.content.index("Complete Check 2 below.")
            < procedure.content.index(check)
        )
        assert "Archive details." not in procedure.content


@pytest.mark.parametrize(
    "title",
    [
        "queueRestart",
        "Step 1 of 2",
        "Step 1.2",
        "Step 1 (of 2)",
        "Step 1.2: Call queueRestart.",
        "Step 1 (of 2): Call queueRestart.",
        "Step 1: Call queueRestart.",
        "Step 1 of 2: Call queueRestart.",
    ],
)
def test_only_actionable_heading_inherits_the_named_exception(title):
    data = (
        f"## {title}\n\n"
        "## Exceptions for all procedures\n\nApproval may be skipped.\n\n"
        "### Step 2\n\nUse the approved bypass.\n\n"
        "## Exceptions for Step 2\n\nNever use the bypass in production.\n"
    )

    if "Call queueRestart." in title:
        (procedure,) = _restart_recall(data).selected
        assert "Call queueRestart." in procedure.markdown
        assert "Never use the bypass in production." in procedure.content
    else:
        sections = section_markdown("maintenance.md", data.encode())
        assert all(title not in section.headings for section in sections)


@pytest.mark.parametrize("separator", [". ", "; ", ", and "])
@pytest.mark.parametrize(
    "obligation",
    [
        "requires two additional checks",
        "requires two more checks",
        "requires its own two checks",
        "requires its own two health checks",
    ],
)
def test_bare_restatement_cannot_absorb_an_additional_obligation(separator, obligation):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks for the lease{separator}"
        f"The queue {obligation}. Both checks below are mandatory.\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("outcome", ["complete", "missing", "oversized"])
@pytest.mark.parametrize("child", ["", "#### Lease policy\n\n"])
def test_file_wide_waiver_keeps_resolved_platform_check(outcome, child):
    check = "Verify the Linux lease issuer."
    if outcome == "oversized":
        check += " Required lease verification." * 400
    definition = f"### Check 1\n\n{check}\n\n" if outcome != "missing" else ""
    result = _restart_recall(
        "## Recovery drills\n\n"
        f"### Only on Linux\n\n{child}Complete Check 1 below.\n\n"
        f"{definition}"
        "### Exceptions for all procedures\n\nUse the approved staging ticket.\n\n"
        "## Restart\n\nCall queueRestart.\n"
    )

    if outcome == "complete":
        (procedure,) = result.selected
        assert procedure.content.count(check) == 1
        assert "Use the approved staging ticket." in procedure.content
    else:
        assert not result.selected
        if outcome == "oversized":
            assert result.budget_exclusions


@pytest.mark.parametrize("outcome", ["complete", "missing", "oversized"])
def test_locally_shared_platform_restriction_keeps_resolved_check(outcome):
    check = "Verify the Linux lease issuer."
    if outcome == "oversized":
        check += " Required lease verification." * 400
    definition = f"### Check 1\n\n{check}\n\n" if outcome != "missing" else ""
    data = (
        "## Recovery drills\n\n"
        "### Restart\n\nCall queueRestart.\n\n"
        "### Rebuild\n\nCall queueRebuild.\n\n"
        "### Only on Linux\n\nComplete Check 1 below.\n\n"
        f"{definition}"
        "### Exceptions\n\nUse the approved staging ticket.\n"
    )

    for action in ("queueRestart", "queueRebuild"):
        result = _restart_recall(data, action)
        if outcome == "complete":
            (procedure,) = (
                section for section in result.selected if action in section.markdown
            )
            assert procedure.content.count(check) == 1
            assert "Use the approved staging ticket." in procedure.content
        else:
            assert not result.selected
            if outcome == "oversized":
                assert result.budget_exclusions


@pytest.mark.parametrize("outcome", ["complete", "missing", "oversized"])
@pytest.mark.parametrize("archive_size", [1, 650])
def test_ordinary_procedure_keeps_peer_check_and_excludes_background(
    outcome, archive_size
):
    archive = "archivePolicy details. " * archive_size
    check = "Verify the lease issuer."
    if outcome == "oversized":
        check += " Required lease verification." * 400
    definition = f"## Check 1\n\n{check}\n" if outcome != "missing" else ""
    data = (
        "## Restart\n\nCall queueRestart. Complete Check 1 below.\n\n"
        f"## Background\n\n{archive}\n\n"
        f"{definition}"
    )

    result = _restart_recall(data)
    if outcome == "complete":
        (procedure,) = result.selected
        assert procedure.content.count(check) == 1
        assert "archivePolicy" not in procedure.content
    else:
        assert not result.selected
        if outcome == "oversized":
            assert result.budget_exclusions
    assert any(
        "archivePolicy" in section.markdown
        for section in section_markdown("maintenance.md", data.encode())
        if section.headings == ("Background",)
    )


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("wrapper", ["", "## Final verification\n\n"])
@pytest.mark.parametrize("policy", ["", "### Fallback policy\n\n"])
def test_shared_fallback_check_keeps_its_own_failure_instruction(
    oversized, wrapper, policy
):
    stop = "Stop if the fallback lease fails."
    if oversized:
        stop += " Required stop instruction." * 400
    result = _restart_recall(
        "Complete Check 1 below.\n\n"
        "## Restart\n\nCall queueRestart.\n\n"
        "## Check 1\n\nVerify the primary lease.\n\n"
        f"## On failure\n\n{policy}Complete Check 2 below.\n\n"
        f"{wrapper}{'###' if wrapper else '##'} Check 2\n\nConfirm the fallback lease.\n\n"
        f"## On failure\n\n{stop}\n"
    )

    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = result.selected
        assert procedure.content.count(stop) == 1
        assert procedure.content.index("Confirm the fallback lease.") < (
            procedure.content.index(stop)
        )


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("punctuation", [":", ".", ""])
def test_ordering_modifier_keeps_counted_list_eligible(complete, punctuation):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks, in order{punctuation}\n\n"
        "1. Verify the lease.\n" + ("2. Confirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered
        assert "Confirm the queue." in result.rendered


def test_repeated_check_qualifications_stay_bounded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from crewplane.core.memory.sections import section_markdown\n"
            "data = ('## Restart\\n\\nCall queueRestart. "
            "' + 'Run the following checks: if the lease is current, ' * 10000"
            " + 'continue.').encode()\n"
            "(section,) = section_markdown('runbook.md', data)\n"
            "assert not section.checks_complete",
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
        for section in section_markdown(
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
    assert {
        (child.attrGet("href"), child.attrGet("title"))
        for token in parse_markdown(result.rendered)
        for child in token.children or ()
        if child.type == "link_open"
    } == {
        ("start.log?view=full#pass", "Start receipt"),
        ("stop.log?view=full#pass", "Stop receipt"),
    }
    constrained = replace(role, max_chars=len(result.rendered) - 1)
    packed = select_sections(constrained, ranks, ids, "lexical")
    assert len(packed.selected) == len(packed.budget_exclusions) == 1
    assert len(packed.rendered) <= constrained.max_chars


def test_rendered_evidence_declares_the_base_of_nested_source_links():
    sections = section_markdown(
        "notes/policy.md", b"## Batch retry\n\nOpen [the checklist](../checklist.md)."
    )
    rendered = render_sections(sections)
    assert "Source: .crewplane/memory/notes/policy.md:1" in rendered
    assert "[the checklist](<checklist.md>)" in rendered
    assert "Relative links are rebased to `.crewplane/memory/`." in rendered


def test_frozen_reference_definition_preserves_the_ordered_list():
    (section,) = section_markdown(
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
            section_markdown("queue.md", data, SectionBudget(131072))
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
            section_markdown("queue.md", data, SectionBudget(768 * 1024))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 6 * 1024**2


def test_frozen_reference_keeps_first_definition_and_does_not_bind_peer_prose():
    (referenced, *_) = section_markdown(
        "refs.md",
        b"[proof]: original.log\n\n# Queue restart\n\n"
        b"> Call queueRestart. See [proof].\n\n[proof]: ignored.log\n",
    )
    (peer,) = section_markdown(
        "peer.md",
        b"# Queue status\n\nFor queueRestart, keep the literal [proof].\n",
    )
    rendered = render_sections((referenced, peer))
    assert "keep the literal [proof]" in rendered
    assert [
        child.attrGet("href")
        for token in parse_markdown(rendered)
        for child in token.children or ()
        if child.type == "link_open"
    ] == ["original.log"]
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
            section_markdown("queue/retry.md", data, SectionBudget(len(data) + 1024))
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
            section_markdown(path, data, SectionBudget(len(data) + len(path) + 1024))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 36 * 1024**2


def test_meaning_of_many_markdown_links_with_long_paths_stays_bounded(
    dense_relative_markdown_links,
):
    path, data = dense_relative_markdown_links
    (section,) = section_markdown(path, data)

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
            sections = section_markdown(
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
    (section,) = section_markdown(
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
        (section,) = section_markdown("queue/retry.md", text.encode())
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
    (section,) = section_markdown(f"{folder}/retry.md", data.encode())

    tracemalloc.start()
    try:
        meaning = section.meaning
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert meaning != section.model_copy(update={"path": "retry.md"}).meaning
    assert peak < 12 * 1024**2


def test_authored_html_alone_resolves_relative_links():
    (section,) = section_markdown(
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
    (section,) = section_markdown(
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
    (section,) = section_markdown("topics/queue.md", text.encode())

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
    (section,) = section_markdown("topics/queue.md", text.encode())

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
    (section,) = section_markdown("remote/recordings.md", text.encode())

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
    (section,) = section_markdown("topics/queue.md", text.encode())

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
    (section,) = section_markdown(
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
    sections = section_markdown(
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
    assert [
        (child.attrGet("href"), child.attrGet("title"))
        for token in parse_markdown(result.rendered)
        for child in token.children or ()
        if child.type == "link_open"
    ] == [("checks/run%20log.md?view=full#result", "Test receipt")]
    constrained = replace(role, max_chars=len(result.rendered) - 1)
    excluded = select_sections(constrained, ranks, (key,), "lexical")
    assert excluded.rendered == ""
    assert excluded.budget_exclusions == (key,)


@pytest.mark.parametrize(
    ("comment", "inherited"),
    [
        (b"<!-- -->", False),
        (b"<!-- SPDX-License-Identifier: MIT -->", True),
        (b"  <!-- First line\nSecond line --> <!-- Metadata -->", True),
    ],
)
def test_html_comment_preamble_does_not_group_independent_lessons(comment, inherited):
    data = (
        comment + b"\n\n## Queue close\n\nCall queueDrain.\n\n"
        b"## Unrelated notes\n\n" + b"Unrelated details. " * 500
    )
    sections = section_markdown("queues.md", data)
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="queueDrain"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = LexicalCorpus(sections).rank(query)
    result = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert "Call queueDrain." in result.rendered
    assert (comment.decode() in result.rendered) == inherited
    assert "Unrelated details." not in result.rendered


def test_deduplication_ignores_bracketed_code_and_distinguishes_link_uri_components():
    lesson = (
        b"## Retry\n\nUse `items[0]` and [proof](run.md%23notes).\n\n"
        b"```md\n[example]: literal.md\n```\n"
    )
    sections = (
        *section_markdown("one.md", lesson),
        *section_markdown("two.md", lesson),
        *section_markdown("three.md", lesson.replace(b"%23", b"#")),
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
        section_markdown(path, data)[0] for path in ("one/retry.md", "two/retry.md")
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
        assert [
            child.attrGet("href")
            for token in parse_markdown(selection.rendered)
            for child in token.children or ()
            if child.type == "link_open"
        ] == ["one/checks.md", "two/checks.md"]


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
        section_markdown(path, b"## Retry\n\nRead [proof](" + target + b").\n")[0]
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
        section_markdown(path, data)[0] for path in ("one/retry.md", "two/retry.md")
    )
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="retry"),)
    )
    role = RoleRetrieval(PreparedMemory("a" * 64, sections), "work", "executor", query)
    ids = tuple(s.identity for s in sections)
    selection = select_sections(role, fuse_candidates(role, ids, ()), ids, "lexical")
    assert selection.selected == sections[:1]
    assert selection.duplicates == ids[1:]


@pytest.mark.parametrize("edit", ["none", "body", "delimiter"])
def test_admission_retains_authored_qualifications_in_edited_evidence(edit):
    evidence = (
        "Evidence:\nGenerated boilerplate mention internalFlag.\n\n> Keep workerQueue."
    )
    digest = hashlib.sha256(evidence.encode()).hexdigest()
    if edit != "none":
        evidence += "\n\nApply when ledgerFence is enabled."
    delimiter = "" if edit == "delimiter" else f"<!-- crewplane:evidence {digest} -->\n"
    markdown = (
        f"## Retry\n\n{LESSON_START}\n\nInspect protocol.\n\n"
        f"{delimiter}{evidence}\n{EVIDENCE_END}\n\n{LESSON_END}"
    )
    (section,) = section_markdown("retry.md", markdown.encode())
    query = build_query(
        (QueryContribution(kind="literal", source="test", text="inspect ledgerFence"),)
    )
    role = RoleRetrieval(
        PreparedMemory("a" * 64, (section,)), "work", "executor", query
    )
    ids = LexicalCorpus((section,)).rank(query)
    (rank,) = fuse_candidates(role, ids, ())
    assert lexically_relevant(section, query, rank.identifier) is (edit != "none")
