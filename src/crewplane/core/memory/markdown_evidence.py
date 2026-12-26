"""Locate supported evidence targets in authored HTML attributes."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from markdown_it.token import Token

from .markdown import BoundedHTMLParser, validate_html_relocation
from .markdown_css import css_url_spans, deliverable_css_urls
from .markdown_uri import normalize_html_url

_HTML_EVIDENCE_TAG = re.compile(
    r"<(?:a|img|source|video)(?=[\t\n\f\r />])", re.IGNORECASE
)
_STYLED_HTML = re.compile(
    r"<style(?=[\t\n\f\r />])|[ \t\n\f\r]style\s*=", re.IGNORECASE
)
HTML_EVIDENCE_ATTRIBUTES = {
    "a": {"href"},
    "img": {"src", "srcset"},
    "source": {"src", "srcset"},
    "video": {"src", "poster"},
}
_SRCSET_SEPARATORS = re.compile(r"[\t\n\f\r ,]*")
_SRCSET_URL = re.compile(r"[^\t\n\f\r ]+")
_SRCSET_DESCRIPTOR_PART = re.compile(r"[^,(]+|\([^)]*\)?|,")
_HTML_ATTRIBUTE = re.compile(
    r"""(?P<name>[^\t\n\f\r =<>/]+)(?:[\t\n\f\r ]*=[\t\n\f\r ]*"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\t\n\f\r >]+))?"""
)


@dataclass(frozen=True)
class HTMLTarget:
    value: str
    valueless: bool = False


@dataclass(frozen=True)
class ResponsiveTargets:
    value: str


@dataclass(frozen=True)
class StyleTargets:
    value: str
    verify: bool


type EvidenceTarget = tuple[str, str] | HTMLTarget | ResponsiveTargets | StyleTargets
type EvidenceEdit = tuple[int, int, EvidenceTarget]


def has_inline_evidence(text: str) -> bool:
    return "](" in text or has_html_evidence(text)


def has_html_evidence(text: str) -> bool:
    return "<" in text and bool(
        _HTML_EVIDENCE_TAG.search(text) or _STYLED_HTML.search(text)
    )


def validate_html_evidence_relocation(
    blocks: list[Token], directory_changed: bool
) -> None:
    """Reject document-relative HTML destinations outside frozen link delivery."""
    validate_html_relocation(blocks, HTML_EVIDENCE_ATTRIBUTES, directory_changed)


def responsive_urls(value: str) -> Iterator[tuple[int, int, str]]:
    # URL tokens can contain commas (for example, in data URLs). Only the
    # trailing commas or a comma outside a descriptor's parentheses separate candidates.
    position = 0
    while separators := _SRCSET_SEPARATORS.match(value, position):
        url = _SRCSET_URL.match(value, separators.end())
        if url is None:
            return
        target = url[0].rstrip(",")
        yield url.start(), url.start() + len(target), target
        position = url.end()
        if len(target) == len(url[0]):
            while part := _SRCSET_DESCRIPTOR_PART.match(value, position):
                position = part.end()
                if part[0] == ",":
                    break


def resolve_responsive_url(resolve: Callable[[str], str], target: str) -> str:
    resolved = resolve(target)
    return "./" + resolved if resolved.startswith(",") else resolved


class _HTMLEvidenceEdits(BoundedHTMLParser):
    def __init__(
        self, text: str, resolve: Callable[[str], str], verify_styles: bool
    ) -> None:
        super().__init__()
        self.edits: list[EvidenceEdit] = []
        self.resolve = resolve
        self.verify_styles = verify_styles
        self.line_starts = [0, *(line.end() for line in re.finditer("\n", text))]
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "style" and self.verify_styles:
            raise ValueError(
                "An embedded stylesheet's destinations cannot be verified."
            )
        names = HTML_EVIDENCE_ATTRIBUTES.get(tag, ())
        replacements: dict[str, EvidenceTarget] = {}
        seen: set[str] = set()
        for name, value in attrs:
            if (name != "style" and name not in names) or name in seen:
                continue
            seen.add(name)
            if value is None:
                if tag == "a" and name == "href":
                    replacements[name] = HTMLTarget("", valueless=True)
            elif target := self._changed_target(name, value):
                replacements[name] = target
        if not replacements:
            return
        line, column = self.getpos()
        offset = self.line_starts[line - 1] + column
        for attribute in _HTML_ATTRIBUTE.finditer(
            self.get_starttag_text() or "", 1 + len(tag)
        ):
            if (
                target := replacements.pop(attribute["name"].lower(), None)
            ) is not None:
                start, end = attribute.span("value")
                if isinstance(target, HTMLTarget) and target.valueless:
                    start = end = attribute.end("name")
                elif start < 0:
                    raise ValueError("An HTML evidence attribute could not be mapped.")
                self.edits.append((offset + start, offset + end, target))
        if replacements:
            raise ValueError("An HTML evidence attribute could not be mapped.")

    def _changed_target(self, name: str, value: str) -> EvidenceTarget | None:
        if name == "style":
            return self._style_target(value)
        if name == "srcset":
            if any(
                resolve_responsive_url(self.resolve, url) != url
                for _, _, url in responsive_urls(value)
            ):
                return ResponsiveTargets(value)
            return None
        normalized = normalize_html_url(value)
        return HTMLTarget(normalized) if self.resolve(normalized) != value else None

    def _style_target(self, value: str) -> StyleTargets | None:
        urls = (
            css_url_spans(value) if self.verify_styles else deliverable_css_urls(value)
        )
        if any(
            self.resolve(normalize_html_url(url.value)) != url.value for url in urls
        ):
            return StyleTargets(value, self.verify_styles)
        return None


def html_evidence_edits(
    text: str, resolve: Callable[[str], str], verify_styles: bool = False
) -> list[EvidenceEdit]:
    if has_html_evidence(text):
        return _HTMLEvidenceEdits(text, resolve, verify_styles).edits
    return []
