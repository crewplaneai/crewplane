"""Compare complete advice and resolved references, never display titles or topics."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from .lesson_inline import inline_parts
from .markdown import (
    parse_markdown,
    reference_definitions,
    trim_blank_lines,
    validate_html_targets,
)
from .markdown_delivery import evidence_destination, token_content_with_links
from .markdown_evidence import HTML_EVIDENCE_ATTRIBUTES
from .markdown_meaning import comparable_list_item
from .markdown_uri import (
    decode_memory_fragment,
    decode_unreserved,
    linked_path,
    memory_relative_uri,
    resolve_uri_path,
    target_depends_on_source,
)
from .models import PARTIAL_VERIFICATION, digest_payload
from .project import MEMORY_ROOT
from .verification_reminders import (
    ComparisonBlock,
    has_verification_reminder,
    strip_verification_reminders,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from markdown_it.token import Token

    from .lesson_comparison import SectionRevision
    from .sections import MarkdownSection


@dataclass(frozen=True)
class LessonKeys:
    """Group by rule, but confirm a save only against fully qualified advice."""

    rule: str
    has_reminder: bool

    @property
    def advice(self) -> str:
        if self.has_reminder:
            return digest_payload((self.rule, PARTIAL_VERIFICATION))
        return self.rule


@dataclass(frozen=True)
class LessonMatcher:
    """Compare complete lessons in a captured corpus or a caller-selected subset."""

    sections: tuple[MarkdownSection, ...]
    resolve_alias: Callable[[str], str | None] | None = None
    memory_root: Path = Path(MEMORY_ROOT)

    def find_exact_revision(self, target: SectionRevision) -> MarkdownSection | None:
        matches = [
            section
            for section in self.sections
            if section.path == target.path
            and section.identity == target.section_id
            and digest_payload(section.content) == target.content_digest
        ]
        return matches[0] if len(matches) == 1 else None

    def proposal_key(self, source: str, markdown: str) -> str | None:
        """Only the complete, qualified advice can confirm an existing lesson."""
        try:
            return self.proposal_keys(source, markdown).advice
        except ValueError:
            return None

    def proposal_keys(self, source: str, markdown: str) -> LessonKeys:
        """Require one complete bullet and preserve parse failures for classification."""
        from .sections import section_markdown

        markdown = trim_blank_lines(markdown)
        sections = section_markdown(source, markdown.encode())
        if (
            len(sections) != 1
            or sections[0].markdown != markdown
            or not sections[0].checks_complete
        ):
            raise ValueError("A proposal must contain one complete bullet.")
        return self._comparison_keys(sections[0])

    def advice_key(self, section: MarkdownSection) -> str:
        """Include qualifications when confirming or deduplicating advice."""
        return self._comparison_keys(section).advice

    def _comparison_keys(self, section: MarkdownSection) -> LessonKeys:
        """Derive the full advice and replacement veto from the same parsed blocks."""
        env: dict[str, object] = {}
        if section.references:
            parse_markdown(section.references, env)
        markdown = comparable_list_item(section.markdown, reference_definitions(env))
        parsed = parse_markdown(markdown, env)
        try:
            if "<" in markdown:
                validate_html_targets(parsed, HTML_EVIDENCE_ATTRIBUTES)
            return self._block_keys(section, parsed)
        except ValueError:
            # Unmapped attributes and styles can depend on the original document.
            key = digest_payload((section.path, section.content))
            return LessonKeys(key, has_verification_reminder(parsed))

    def _block_keys(self, section: MarkdownSection, parsed: list[Token]) -> LessonKeys:
        def resolve(target: str) -> str:
            # A long source path may prefix thousands of links in the same bullet.
            return digest_payload(
                _copy_destination(
                    section.path, target, self.resolve_alias, self.memory_root
                )
            )

        blocks: list[ComparisonBlock] = []
        for block in parsed:
            content = (
                inline_parts(block.children or (), resolve)
                if block.type == "inline"
                else token_content_with_links(block, resolve)
            )
            kind, info = block.type, block.info
            if kind == "list_item_open":
                # Ordered lists number items from the list's start attribute.
                info = ""
            elif kind == "fence":
                info = info.strip()
                if not info:
                    kind = "code_block"
            blocks.append((kind, block.tag, block.attrs, info, content))
        has_reminder = strip_verification_reminders(parsed, blocks)
        return LessonKeys(digest_payload((section.scope, blocks)), has_reminder)

    @cached_property
    def _keys(self) -> tuple[LessonKeys, ...]:
        return tuple(self._comparison_keys(section) for section in self.sections)

    def find_matching_advice(
        self, source: str, markdown: str
    ) -> tuple[MarkdownSection, ...]:
        return self.find_matching_key(self.proposal_key(source, markdown))

    def find_matching_key(self, key: str | None) -> tuple[MarkdownSection, ...]:
        if key is None:
            return ()
        return tuple(
            section
            for section, keys in zip(self.sections, self._keys, strict=True)
            if key == keys.advice
            and section.checks_complete
            and has_standalone_scope(section)
        )

    @cached_property
    def _copy_keys(self) -> dict[MarkdownSection, str]:
        return {
            section: keys.rule
            for section, keys in zip(self.sections, self._keys, strict=True)
        }

    @cached_property
    def _copies_by_key(self) -> dict[str, tuple[MarkdownSection, ...]]:
        groups: dict[str, list[MarkdownSection]] = {}
        for section in self.sections:
            groups.setdefault(self._copy_keys[section], []).append(section)
        return {key: tuple(group) for key, group in groups.items()}

    def find_equivalent_copies(
        self, original: MarkdownSection
    ) -> tuple[MarkdownSection, ...]:
        """A missing verification reminder can veto a write, never confirm a save."""
        copy_key = self._copy_keys.get(original)
        if copy_key is None:
            copy_key = self._comparison_keys(original).rule
        return self._copies_by_key.get(copy_key, ())


def _root_path(path: str) -> str:
    # Preserve empty segments and trailing slashes. Traversal stops at the URL root.
    resolved = resolve_uri_path("", path[1:])
    return "/" + re.sub(r"^(?:\.\./)+", "", resolved)


def _copy_destination(
    source: str,
    target: str,
    resolve_alias: Callable[[str], str | None] | None,
    memory_root: Path,
) -> str:
    destination = evidence_destination(source, target)
    resource, hash_mark, fragment = destination.partition("#")
    path, question_mark, query = resource.partition("?")
    normalized = decode_unreserved(path)
    fragment_key = decode_unreserved(fragment)
    absolute = re.fullmatch(r"(https?:)?//([^/]+)(/.*)?", normalized, re.IGNORECASE)
    if absolute:
        scheme = (absolute[1] or "").lower()
        user, at, host = absolute[2].rpartition("@")
        host = host.lower()
        if scheme:
            host = host.removesuffix(":443" if scheme == "https:" else ":80")
        normalized = f"{scheme}//{user}{at}{host}" + _root_path(absolute[3] or "/")
    elif path.startswith("/") and not path.startswith("//"):
        normalized = _root_path(normalized)
    elif target_depends_on_source(path, directory_changed=True):
        normalized = memory_relative_uri(memory_root, normalized)
        if resolve_alias is not None:
            normalized = resolve_alias(normalized) or normalized
        if fragment and linked_path(normalized) is not None:
            fragment_key = decode_memory_fragment(fragment)
    return (
        normalized + question_mark + decode_unreserved(query) + hash_mark + fragment_key
    )


def has_standalone_scope(section: MarkdownSection) -> bool:
    """Live bullets carry their complete scope rather than inheriting headings."""
    return not section.scope
