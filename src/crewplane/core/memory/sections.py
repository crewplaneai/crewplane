"""Source-accurate, complete top-level Markdown lessons.

Live memory has one grammar: one top-level list item is one lesson. Prose and
headings outside an item are not inherited, and nested content stays with it.
"""

import dataclasses as _dataclasses
import hashlib
import typing as _typing
from functools import cache

from . import generated_evidence as _generated_evidence
from . import markdown as _markdown
from . import section_models as _section_models
from .bullet_checks import bullet_checks_complete, has_forward_reference
from .markdown_delivery import inline_evidence_links
from .markdown_evidence import has_inline_evidence
from .models import digest_payload

if _typing.TYPE_CHECKING:
    from collections.abc import Callable

    from markdown_it.token import Token

MarkdownSection = _section_models.MarkdownSection
PreparedMemory = _section_models.PreparedMemory
SectionBudget = _section_models.SectionBudget
LESSON_START = _generated_evidence.LESSON_START
LESSON_END = _generated_evidence.LESSON_END
parse_markdown = _markdown.parse_markdown


def section_markdown(
    path: str, data: bytes, budget: SectionBudget | None = None
) -> tuple[MarkdownSection, ...]:
    """Read complete list items using CommonMark block spans and raw content.

    A supplied budget is charged in source order for each authored section
    and then for its delivery if different. Charges remain in effect if a
    later operation fails, including delivery of the current section.

    Raises:
        SectionBudgetExceeded: Markdown parsing or expansion exceeds its limit.
    """
    if budget is None:
        budget = SectionBudget()
    text = data.decode("utf-8-sig")
    source_hash = hashlib.sha256(data).hexdigest()
    lines = _markdown.markdown_lines(text)
    env: dict[str, object] = {}
    blocks = parse_markdown(text, env)
    document = _Document(path, source_hash, lines, _markdown.reference_definitions(env))
    return document.sections(blocks, budget)


@_dataclasses.dataclass
class _ListItem:
    first: int
    last: int
    labels: set[str] = _dataclasses.field(default_factory=set)
    needs_checks: bool = False

    def include(self, token: "Token") -> None:
        self.labels.update(_markdown.reference_labels(token))
        self.needs_checks = (
            self.needs_checks or token.type == "fence" or has_forward_reference(token)
        )

    def external_references(
        self, references: dict[str, _markdown.ReferenceDefinition]
    ) -> str:
        missing = sorted(
            label
            for label in self.labels
            if not self.first <= references[label]["map"][0] < self.last
        )
        return "\n".join(
            f"[{label}]: "
            + _markdown.reference_target(
                references[label]["href"], references[label]["title"]
            )
            for label in missing
        )


@_dataclasses.dataclass
class _Document:
    path: str
    source_hash: str
    lines: list[str]
    references: dict[str, _markdown.ReferenceDefinition]

    def sections(
        self, blocks: list["Token"], budget: SectionBudget
    ) -> tuple[MarkdownSection, ...]:
        @cache
        def binding_digest(label: str) -> str:
            definition = self.references[label]
            return digest_payload((label, definition["href"], definition["title"]))

        sections: list[MarkdownSection] = []
        context: dict[int, str | None] = {0: None}
        item: _ListItem | None = None
        for token in blocks:
            if token.type == "list_item_open" and token.level == 1 and token.map:
                item = _ListItem(token.map[0], token.map[1])
            elif item is None:
                _update_permission_context(context, token, self.lines, binding_digest)
            elif token.type == "list_item_close" and token.level == 1:
                section = self._authored_section(item, context[max(context)])
                sections.append(self._prepare(section, item.needs_checks, budget))
                item = None
            else:
                item.include(token)
        return tuple(sections)

    def _authored_section(
        self, item: _ListItem, context_digest: str | None
    ) -> MarkdownSection:
        references = item.external_references(self.references)
        return MarkdownSection(
            path=self.path,
            line=item.first + 1,
            source_hash=self.source_hash,
            headings=(),
            scope="",
            context_digest=context_digest,
            markdown="".join(self.lines[item.first : item.last]).rstrip("\r\n"),
            references=references,
        )

    def _prepare(
        self, section: MarkdownSection, needs_checks: bool, budget: SectionBudget
    ) -> MarkdownSection:
        budget.charge_section(section)
        content = section.content
        if has_inline_evidence(content) or (self.references and "[" in content):
            size, delivery = inline_evidence_links(
                self.path, content, self.references, budget.remaining
            )
            if delivery != content:
                budget.charge(size)
                section = section.model_copy(update={"delivery": delivery})
        if needs_checks and not bullet_checks_complete(section.markdown):
            section = section.model_copy(update={"checks_complete": False})
        return section


def _update_permission_context(
    context: dict[int, str | None],
    token: "Token",
    lines: list[str],
    binding_digest: "Callable[[str], str]",
) -> None:
    """Bind permissions to enclosing headings and prose without adding either to recall."""
    # A top-level quote can bind references at any nesting depth.
    if token.type == "inline":
        bindings = tuple(
            binding_digest(label) for label in _markdown.reference_labels(token)
        )
        if bindings:
            level = max(context)
            context[level] = digest_payload((context[level], bindings))
        return
    if token.level != 0 or not token.map:
        return
    if token.type == "heading_open":
        depth = int(token.tag[1:])
        while max(context) >= depth:
            del context[max(context)]
        context[depth] = context[max(context)]
    elif token.type not in {"paragraph_open", "blockquote_open", "html_block"}:
        return
    level = max(context)
    start, end = token.map
    authored = "".join(lines[start:end]).rstrip("\r\n")
    context[level] = digest_payload((context[level], token.tag, authored))
