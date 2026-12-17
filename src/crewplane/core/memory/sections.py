"""Source-accurate, complete top-level Markdown lessons.

Live memory has one grammar: one top-level list item is one lesson. Prose and
headings outside an item are not inherited, and nested content stays with it.
"""

import hashlib
from functools import cache

from . import generated_evidence as _generated_evidence
from . import markdown as _markdown
from . import section_models as _section_models
from .bullet_checks import bullet_checks_complete, has_forward_reference
from .markdown_delivery import inline_evidence_links
from .markdown_evidence import has_inline_evidence
from .models import digest_payload

MarkdownSection = _section_models.MarkdownSection
PreparedMemory = _section_models.PreparedMemory
SectionBudget = _section_models.SectionBudget
LESSON_START = _generated_evidence.LESSON_START
LESSON_END = _generated_evidence.LESSON_END
parse_markdown = _markdown.parse_markdown


def section_markdown(
    path: str, data: bytes, budget: SectionBudget | None = None
) -> tuple[MarkdownSection, ...]:
    """Read complete list items using CommonMark block spans and raw content."""
    if budget is None:
        budget = SectionBudget()
    text = data.decode("utf-8-sig")
    source_hash = hashlib.sha256(data).hexdigest()
    lines = _markdown.markdown_lines(text)
    env: dict[str, object] = {}
    blocks = parse_markdown(text, env)
    references = _markdown.reference_definitions(env)

    @cache
    def binding_digest(label: str) -> str:
        definition = references[label]
        return digest_payload((label, definition["href"], definition["title"]))

    sections: list[MarkdownSection] = []
    span: tuple[int, int] | None = None
    labels: set[str] = set()
    needs_checks = False
    # Bind permissions to enclosing headings and prose without adding either to recall.
    context: dict[int, str | None] = {0: None}
    for token in blocks:
        if (
            token.level == 0
            and token.map
            and token.type in {"heading_open", "paragraph_open", "blockquote_open"}
        ):
            if token.type == "heading_open":
                depth = int(token.tag[1:])
                while max(context) >= depth:
                    del context[max(context)]
                context[depth] = context[max(context)]
            level = max(context)
            start, end = token.map
            authored = "".join(lines[start:end]).rstrip("\r\n")
            context[level] = digest_payload((context[level], token.tag, authored))
        # A top-level quote can bind references at any nesting depth.
        if span is None and token.type == "inline":
            bindings = tuple(
                binding_digest(label) for label in _markdown.reference_labels(token)
            )
            if bindings:
                level = max(context)
                context[level] = digest_payload((context[level], bindings))
        if token.type == "list_item_open" and token.level == 1 and token.map:
            span = (token.map[0], token.map[1])
            labels.clear()
            needs_checks = False
            continue
        if span is None:
            continue
        if token.type != "list_item_close" or token.level != 1:
            labels.update(_markdown.reference_labels(token))
            needs_checks = (
                needs_checks or token.type == "fence" or has_forward_reference(token)
            )
            continue
        first, last = span
        span = None
        missing = sorted(
            label for label in labels if not first <= references[label]["map"][0] < last
        )
        section = MarkdownSection(
            path=path,
            line=first + 1,
            source_hash=source_hash,
            headings=(),
            scope="",
            context_digest=context[max(context)],
            markdown="".join(lines[first:last]).rstrip("\r\n"),
            references="\n".join(
                f"[{label}]: "
                + _markdown.reference_target(
                    references[label]["href"], references[label]["title"]
                )
                for label in missing
            ),
        )
        budget.charge_section(section)
        content = section.content
        if has_inline_evidence(content) or (references and "[" in content):
            size, delivery = inline_evidence_links(
                path, content, references, budget.remaining
            )
            if delivery != content:
                budget.charge(size)
                section = section.model_copy(update={"delivery": delivery})
        if needs_checks and not bullet_checks_complete(section.markdown):
            section = section.model_copy(update={"checks_complete": False})
        sections.append(section)
    return tuple(sections)
