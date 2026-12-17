"""Compare complete advice and resolved references, never display titles or topics."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from .markdown import (
    BoundedHTMLParser,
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
    normalize_html_url,
    resolve_uri_path,
    target_depends_on_source,
)
from .models import PARTIAL_VERIFICATION, digest_payload
from .project import MEMORY_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from markdown_it.token import Token

    from .lesson_comparison import SectionRevision
    from .sections import MarkdownSection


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
            return self.proposal_keys(source, markdown)[0]
        except ValueError:
            return None

    def proposal_keys(self, source: str, markdown: str) -> tuple[str, str]:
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
        advice, _ = self._comparison_keys(section)
        return advice

    def _comparison_keys(self, section: MarkdownSection) -> tuple[str, str]:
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
            return key, key

    def _block_keys(
        self, section: MarkdownSection, parsed: list[Token]
    ) -> tuple[str, str]:
        def resolve(target: str) -> str:
            # A long source path may prefix thousands of links in the same bullet.
            return digest_payload(
                _copy_destination(
                    section.path, target, self.resolve_alias, self.memory_root
                )
            )

        blocks = []
        for block in parsed:
            content = (
                _inline_parts(block.children or (), resolve)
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
        # Compare the reminder as a qualification of the whole bullet. Its
        # position can change, but a save still requires the qualification.
        has_reminder = False
        for index in reversed(_paragraph_indices(parsed, level=2)):
            parts = blocks[index][-1]
            if not isinstance(parts, list):
                continue
            if _strip_reminder(parts):
                has_reminder = True
            if not parts or parts == [""]:
                del blocks[index - 1 : index + 2]
        rule = digest_payload((section.scope, blocks))
        if has_reminder:
            return digest_payload((rule, PARTIAL_VERIFICATION)), rule
        return rule, rule

    @cached_property
    def _keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._comparison_keys(section) for section in self.sections)

    def find_matching_advice(
        self, source: str, markdown: str
    ) -> tuple[MarkdownSection, ...]:
        key = self.proposal_key(source, markdown)
        if key is None:
            return ()
        return tuple(
            section
            for section, (candidate, _) in zip(self.sections, self._keys, strict=True)
            if key == candidate
            and section.checks_complete
            and has_standalone_scope(section)
        )

    @cached_property
    def _copy_keys(self) -> dict[MarkdownSection, str]:
        return {
            section: key
            for section, (_, key) in zip(self.sections, self._keys, strict=True)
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
            _, copy_key = self._comparison_keys(original)
        return self._copies_by_key.get(copy_key, ())


_VERIFICATION = re.compile(rf"(?<!\S){re.escape(PARTIAL_VERIFICATION)}(?!\S)")


def _paragraph_indices(blocks: list[Token], level: int) -> list[int]:
    """Locate direct prose, excluding headings, examples and nested procedures."""
    return [
        index - 1
        for index, token in enumerate(blocks)
        if token.type == "paragraph_close" and token.level == level
    ]


def _reminder_edits(parts: list[object]) -> list[tuple[int, str]]:
    """Locate the verification sentence and preserve all surrounding prose."""
    edits = []
    for index, part in enumerate(parts):
        if isinstance(part, str):
            remaining, count = _VERIFICATION.subn("", part)
            if count:
                edits.append((index, _normalized_prose(remaining)))
    return edits


def has_verification_reminder(blocks: list[Token]) -> bool:
    """The renderer sees the body before it is wrapped in a list item."""
    return any(
        _reminder_edits(_inline_parts(blocks[index].children or ()))
        for index in _paragraph_indices(blocks, level=0)
    )


def _strip_reminder(parts: list[object]) -> bool:
    edits = _reminder_edits(parts)
    for index, text in reversed(edits):
        starts_line = index == 0 or parts[index - 1] == ("hardbreak", "", {})
        ends_line = index + 1 == len(parts) or parts[index + 1] == ("hardbreak", "", {})
        if starts_line:
            text = text.lstrip(" ")
        if ends_line:
            text = text.rstrip(" ")
        if not text and starts_line and ends_line:
            # Drop one adjacent hard break with a line containing only the reminder.
            first = max(0, index - 1)
            del parts[first : first + 2]
        else:
            parts[index] = text
    return bool(edits)


class _Anchor(BoundedHTMLParser):
    """Expose ordinary inline HTML anchors as Markdown link attributes."""

    attrs: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        if (
            "href" not in values
            or len(values) != len(attrs)
            or values.keys() - {"href", "title"}
        ):
            return
        self.attrs = {
            "href": quote(
                normalize_html_url(values["href"] or ""),
                safe=":/?#[]@!$&'()*+,;=%",
            )
        }
        if title := values.get("title"):
            self.attrs["title"] = title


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


def _prose_fragment(token: Token) -> str | None:
    """Keep soft wraps and cosmetic emphasis in the same run of prose."""
    if token.type == "text":
        return token.content
    if token.type == "softbreak":
        return " "
    if token.type in {"em_open", "em_close", "strong_open", "strong_close"}:
        return ""
    if token.type == "html_inline" and re.fullmatch(
        r"</?(?:strong|em|b|i)\s*>", token.content, re.IGNORECASE
    ):
        return ""
    return None


def _normalized_prose(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _inline_parts(
    tokens: Sequence[Token], resolve: Callable[[str], str] | None = None
) -> list[object]:
    parts: list[object] = []
    text: list[str] = []

    def flush_prose(ends_line: bool) -> None:
        prose = _normalized_prose("".join(text))
        text.clear()
        if not parts or parts[-1] == ("hardbreak", "", {}):
            prose = prose.lstrip(" ")
        parts.append(prose.rstrip(" ") if ends_line else prose)

    in_code = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        fragment = None if in_code else _prose_fragment(token)
        if fragment is not None:
            text.append(fragment)
            continue
        if token.type == "hardbreak" or (
            not in_code
            and token.type == "html_inline"
            and re.fullmatch(r"<br\s*/?>", token.content, re.IGNORECASE)
        ):
            flush_prose(ends_line=True)
            parts.append(("hardbreak", "", {}))
            continue
        flush_prose(ends_line=False)
        if token.type == "html_inline" and re.match(
            r"</?code(?:\s|>)", token.content, re.IGNORECASE
        ):
            if (
                re.fullmatch(r"<code\s*>", token.content, re.IGNORECASE)
                and index + 1 < len(tokens)
                and tokens[index].type == "text"
                and tokens[index + 1].type == "html_inline"
                and re.fullmatch(
                    r"</code\s*>", tokens[index + 1].content, re.IGNORECASE
                )
            ):
                parts.append(("code_inline", tokens[index].content, {}))
                index += 2
                continue
            in_code = not token.content.startswith("</")
        if resolve is None:
            # Rendering needs the prose boundaries without resolving or changing links.
            parts.append((token.type, token.content, token.attrs))
            continue
        if token.type == "html_inline":
            if re.fullmatch(r"</a\s*>", token.content, re.IGNORECASE):
                parts.append(("link_close", "", {}))
                continue
            anchor = _Anchor()
            anchor.feed(token.content)
            anchor.close()
            if anchor.attrs is not None:
                attrs = anchor.attrs
                attrs["href"] = resolve(attrs["href"])
                parts.append(("link_open", "", attrs))
                continue
        if token.type in {"link_open", "image"}:
            key = "href" if token.type == "link_open" else "src"
            token.attrSet(key, resolve(str(token.attrs[key])))
        content = (
            _inline_parts(token.children or (), resolve)
            if token.type == "image"
            else token_content_with_links(token, resolve)
        )
        parts.append((token.type, content, token.attrs))
    flush_prose(ends_line=True)
    return parts


def has_standalone_scope(section: MarkdownSection) -> bool:
    """Live bullets carry their complete scope rather than inheriting headings."""
    return not section.scope
