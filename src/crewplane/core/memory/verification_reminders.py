"""Recognize operational verification reminders and remove them for conflict checks."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .lesson_inline import inline_parts
from .markdown import BoundedHTMLParser
from .models import PARTIAL_VERIFICATION

if TYPE_CHECKING:
    from markdown_it.token import Token

type ComparisonBlock = tuple[
    str, str, dict[str, str | int | float], str, str | list[object]
]


def strip_verification_reminders(
    parsed: list[Token], blocks: list[ComparisonBlock]
) -> bool:
    """Strip reminders from comparison blocks, including otherwise empty steps."""
    has_reminder = False
    for index in reversed(_operational_blocks(parsed)):
        content = blocks[index][-1]
        if isinstance(content, str):
            cleaned, stripped = _html_comparison(content)
            has_reminder |= stripped
            if cleaned or not stripped:
                kind, tag, attrs, info, _ = blocks[index]
                blocks[index] = (kind, tag, attrs, info, cleaned)
                continue
            start, end = index, index + 1
        else:
            stripped = _strip_reminder(content)
            has_reminder |= stripped
            if not stripped and parsed[index - 1].type == "heading_open":
                continue
            if content and content != [""]:
                continue
            start, end = index - 1, index + 2
        # A reminder can occupy an entire step, even the only step in a sublist.
        while (
            stripped
            and start > 0
            and end < len(blocks)
            and blocks[start - 1][0]
            in {"list_item_open", "ordered_list_open", "bullet_list_open"}
            and blocks[end][0].endswith("_close")
        ):
            start -= 1
            end += 1
        del blocks[start:end]
    return has_reminder


_REMINDER_TEXT = r"\s+".join(map(re.escape, PARTIAL_VERIFICATION.split()))
_REMINDER = rf"(?:{_REMINDER_TEXT}|\(\s*{_REMINDER_TEXT}\s*\))"
# A reminder on its own line takes one hard break with it.
_VERIFICATION = re.compile(
    rf"^{_REMINDER}\n|\n{_REMINDER}\Z|(?<!\S){_REMINDER}(?!\S)", re.MULTILINE
)


def _clean_prose(text: str) -> tuple[str, int]:
    cleaned, removed = _VERIFICATION.subn("", text)
    if removed:
        cleaned = re.sub(r" ?\n ?", "\n", re.sub(" +", " ", cleaned))
    return cleaned, removed


def _strip_reminder(parts: list[object]) -> bool:
    """Hard breaks stay inside prose. Code and link boundaries end each run."""
    found = False
    for index, part in enumerate(parts):
        if not isinstance(part, str):
            continue
        text, count = _clean_prose(part)
        if not count:
            continue
        found = True
        if not index:
            text = text.lstrip(" ")
        if index + 1 == len(parts):
            text = text.rstrip(" ")
        parts[index] = text
    return found


def _is_example_label(token: Token) -> bool:
    parts = inline_parts(token.children or ())
    return (
        len(parts) == 1
        and isinstance(parts[0], str)
        and re.fullmatch(r"examples?(?: output)?:", parts[0], re.I) is not None
    )


_PROTECTED = {"code", "pre", "blockquote", "script", "style", "textarea"}
_EMPHASIS = {"b", "i", "em", "strong"}
_BLOCKS = re.compile(
    r"h[1-6]|p|div|dl|dt|dd|section|article|aside|main|header|footer|summary|address|"
    r"table|thead|tbody|tfoot|tr|caption|td|th|ol|ul|li"
)


class _HTMLReminders(BoundedHTMLParser):
    """Build a comparison key from visible prose and opaque markup."""

    def __init__(self) -> None:
        super().__init__()
        self.prose: list[str] = []
        self.parts: list[tuple[str, str]] = []
        self.blocks: list[tuple[str, int, int]] = []
        self.emphasis: list[bool] = []
        self.protected = 0
        self.removed = 0

    def flush(self) -> None:
        if not self.prose:
            return
        text, count = _clean_prose("".join(self.prose))
        self.prose.clear()
        self.removed += count
        if self.parts and self.parts[-1][0] == "text":
            # A removed block can leave prose on both sides.
            text = self.parts.pop()[1] + text
        if text and (text.strip(" ") or (self.parts and self.parts[-1][0] != "block")):
            self.parts.append(("text", text))

    def handle_data(self, data: str) -> None:
        if self.protected:
            self.parts.append(("literal", data))
        else:
            self.prose.append(re.sub(r"[ \t\r\n\f]+", " ", data))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.protected:
            if tag in _EMPHASIS:
                self.emphasis.append(bool(attrs))
                if not attrs:
                    return
            if tag == "br" and not attrs:
                self.prose.append("\n")
                return
        self.flush()
        if tag in _PROTECTED:
            self.protected += 1
        if not self.protected and _BLOCKS.fullmatch(tag):
            self.blocks.append((tag, len(self.parts), self.removed))
            kind = "block"
        else:
            kind = "tag"
        self.parts.append((kind, self.get_starttag_text() or ""))

    def handle_endtag(self, tag: str) -> None:
        if not self.protected:
            if tag == "br":
                return
            if tag in _EMPHASIS and self.emphasis and not self.emphasis.pop():
                return
        self.flush()
        kind = "tag"
        if not self.protected and self.blocks and tag == self.blocks[-1][0]:
            _, opening, before = self.blocks.pop()
            # Collapse only wrappers emptied by the removal of a reminder.
            if self.removed > before and len(self.parts) == opening + 1:
                self.parts.pop()
                return
            kind = "block"
        self.parts.append((kind, f"</{tag}>"))
        if tag in _PROTECTED:
            self.protected = max(0, self.protected - 1)

    def handle_comment(self, data: str) -> None:
        self.flush()
        self.parts.append(("comment", data))

    def handle_decl(self, decl: str) -> None:
        self.flush()
        self.parts.append(("declaration", decl))

    def handle_pi(self, data: str) -> None:
        self.flush()
        self.parts.append(("instruction", data))


def _html_comparison(content: str) -> tuple[list[object], bool]:
    parser = _HTMLReminders()
    parser.feed(content)
    parser.close()
    parser.flush()
    parts = parser.parts
    result: list[object] = []
    for index, (kind, value) in enumerate(parts):
        if kind != "text":
            result.append((kind, value))
            continue
        if not index or parts[index - 1][0] == "block":
            value = value.lstrip(" ")
        if index + 1 == len(parts) or parts[index + 1][0] == "block":
            value = value.rstrip(" ")
        if value:
            result.append(re.sub(r"[ \t]+", " ", value))
    return result, bool(parser.removed)


def _operational_blocks(blocks: list[Token]) -> list[int]:
    """Locate operational prose outside quoted or labelled examples."""
    indices = []
    excluded_level = None
    for index, token in enumerate(blocks):
        if excluded_level is not None:
            if token.nesting == -1 and token.level == excluded_level:
                excluded_level = None
            continue
        if token.type == "blockquote_open":
            excluded_level = token.level
        elif token.type in {"ordered_list_open", "bullet_list_open"}:
            if index >= 2 and _is_example_label(blocks[index - 2]):
                excluded_level = token.level
        elif token.type == "html_block":
            # CommonMark can include trailing prose after the last closing tag.
            indices.append(index)
        elif token.type in {"paragraph_close", "heading_close"}:
            indices.append(index - 1)
    return indices


def has_verification_reminder(blocks: list[Token]) -> bool:
    for index in _operational_blocks(blocks):
        block = blocks[index]
        if block.type == "html_block":
            _, has_reminder = _html_comparison(block.content)
            if has_reminder:
                return True
        elif _strip_reminder(inline_parts(block.children or ())):
            return True
    return False
