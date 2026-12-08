"""Compare learned assertions and find equivalent standalone memory sections."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING

from .generated_evidence import (
    LESSON_END,
    LESSON_START,
    verified_lesson_topic,
    without_generated_evidence,
)
from .heading_tokens import visible_heading
from .markdown import (
    bounded_markdown_parser,
    markdown_lines,
    parse_markdown,
    reference_definitions,
    reference_labels,
)
from .markdown_meaning import markdown_meaning
from .markdown_uri import markdown_link_destination
from .models import digest_payload
from .project import MEMORY_TITLE
from .section_scope import lesson_spans, without_project_title

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .markdown import ReferenceDefinition
    from .sections import MarkdownSection


def comparison_title(title: str) -> str:
    """Compare presentation-only markup when the visible title is plain Markdown."""
    if not any(marker in title for marker in ("`", "*", "_")):
        return title
    parser = bounded_markdown_parser({})
    inline = parser.parseInline(title)[0]
    kinds = {token.type for token in inline.children or ()}
    if kinds == {"text"} or kinds - {
        "text",
        "code_inline",
        "em_open",
        "em_close",
        "strong_open",
        "strong_close",
    }:
        return title
    visible = visible_heading(inline)
    # Keep literal references and HTML inside their code spans.
    if "[" in visible or "<" in visible:
        return title
    plain = parser.parse(f"## {visible}")[1].children or ()
    if len(plain) == 1 and plain[0].type == "text" and plain[0].content == visible:
        return visible
    return title


def topics_overlap(first: str | None, second: str | None) -> bool:
    """Match normalized topics, treating an unspecified topic as overlapping."""
    if not first or not second:
        return True
    return (
        comparison_title(first.strip()).casefold()
        == comparison_title(second.strip()).casefold()
    )


def section_topic(section: MarkdownSection) -> str | None:
    """Use a verified recorded topic only when it agrees with the enclosing scope."""
    parent = section.headings[-2] if len(section.headings) > 1 else None
    if parent and comparison_title(parent).casefold() == MEMORY_TITLE.casefold():
        parent = None
    if LESSON_START in section.markdown:
        recorded = verified_lesson_topic(section.markdown)
        return recorded if topics_overlap(recorded, parent) else None
    return parent


def lesson_assertion_meaning(
    source: str,
    markdown: str,
    link_aliases: Mapping[str, str] | None = None,
    inherited_references: str = "",
) -> str:
    """Hash the assertion and bound references without verified evidence excerpts."""
    assertion = (
        without_generated_evidence(markdown)
        .replace(LESSON_START + "\n\n", "", 1)
        .removesuffix(LESSON_END)
        .strip()
    )
    heading, separator, body = assertion.partition("\n")
    if heading.startswith("## "):
        assertion = f"## {comparison_title(heading[3:])}{separator}{body}"
    if "[" not in assertion:
        return markdown_meaning(source, assertion, link_aliases)
    env: dict[str, object] = {}
    try:
        if inherited_references:
            parse_markdown(inherited_references, env)
        parse_markdown(markdown, env)
        definitions = reference_definitions(env)
        bindings = _assertion_bindings(source, assertion, definitions, link_aliases)
    except ValueError:
        return digest_payload((source, markdown, inherited_references))
    # A definition can separate paragraphs, code blocks, or container items.
    meaning = markdown_meaning(
        source,
        assertion,
        link_aliases,
        definitions or None,
        compare_blocks=bool(bindings),
    )
    return digest_payload((meaning, bindings)) if bindings else meaning


def _assertion_bindings(
    source: str,
    assertion: str,
    definitions: dict[str, ReferenceDefinition],
    link_aliases: Mapping[str, str] | None,
) -> tuple[str, ...]:
    env: dict[str, object] = {"references": definitions.copy()}
    blocks = parse_markdown(assertion, env)
    effective_definitions = reference_definitions(env)

    @cache
    def binding_digest(label: str) -> str:
        definition = effective_definitions[label]
        destination = markdown_link_destination(
            source, definition["href"], link_aliases
        )
        return digest_payload((label, destination, definition["title"]))

    return tuple(
        binding_digest(label) for token in blocks for label in reference_labels(token)
    )


def has_standalone_scope(section: MarkdownSection) -> bool:
    """Return whether the section has no enclosing scope beyond the project title."""
    scope = section.scope
    if not scope or scope == f"# {MEMORY_TITLE}":
        return True
    return section.headings[:1] == (MEMORY_TITLE,) and not without_project_title(scope)


def _matching_lesson_markdown(section: MarkdownSection, heading: str) -> str | None:
    if section.markdown.partition("\n")[0].rstrip("\r") == heading:
        return section.markdown
    if (
        not section.headings
        or f"## {comparison_title(section.headings[-1])}" != heading
    ):
        return None
    tokens = parse_markdown(section.markdown)
    first = tokens[0]
    if (
        first.type != "heading_open"
        or not first.map
        or first.map[0]
        or tokens[1].content != section.headings[-1]
    ):
        return None
    # Changing the level of a managed lesson edits its scope.
    if first.tag != "h2" and any(lesson_spans(tokens)):
        return None
    body = "".join(markdown_lines(section.markdown)[first.map[1] :])
    return heading + "\n" + body


def find_duplicate_section(
    sections: tuple[MarkdownSection, ...],
    heading: str,
    meaning: str,
    topic: str | None,
    link_aliases: Mapping[str, str] | None = None,
) -> MarkdownSection | None:
    """Return the first standalone section with matching heading, topic and meaning."""
    if heading.startswith("## "):
        heading = f"## {comparison_title(heading[3:])}"
    return next(
        (
            section
            for section in sections
            if (markdown := _matching_lesson_markdown(section, heading)) is not None
            and has_standalone_scope(section)
            and topics_overlap(topic, section_topic(section))
            and lesson_assertion_meaning(
                section.path, markdown, link_aliases, section.references
            )
            == meaning
        ),
        None,
    )
