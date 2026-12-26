"""Bounded leading and trailing lexical edges for adjacent captured prefixes."""

from __future__ import annotations

import re
import unicodedata
from itertools import chain
from typing import Literal, NamedTuple

from .query_lexical import TOKEN_JOINER_CHARS, TOKEN_PATTERN

_TOKEN_WORD = re.compile(r"\w")


class _MarkEdge(NamedTuple):
    marks: str
    closed: bool


type TokenEdge = Literal["word", "boundary", "joiners"] | _MarkEdge | None


def _joins_path_prefix(suffix: str, text: str) -> bool:
    prefix = unicodedata.normalize("NFKC", suffix)[-2:]
    if not prefix.endswith((".", "/", "\\")):
        return False
    normalized = prefix + unicodedata.normalize("NFKC", text)
    return any(
        match is not None
        and match.lastgroup != "prefix_only"
        and match.end() > len(prefix)
        for match in (
            TOKEN_PATTERN.match(normalized, start) for start in range(len(prefix))
        )
    )


def needs_joined_prefix(following: TokenEdge) -> bool:
    """Return whether deciding a cut needs the whole joined prefix."""
    return following == "word" or isinstance(following, _MarkEdge)


def cuts_token_end(text: str, following: TokenEdge) -> bool:
    """Check whether an omitted right edge would continue the retained token."""
    if following == "word":
        return _token_end_is_word(trailing_token_context(text))
    if not isinstance(following, _MarkEdge):
        return False
    normalized = unicodedata.normalize("NFKC", text)
    for index in range(len(normalized) - 1, -1, -1):
        character = normalized[index]
        if not unicodedata.category(character).startswith("M"):
            if not _TOKEN_WORD.match(character):
                return False
            composed = unicodedata.normalize(
                "NFKC", normalized[index:] + following.marks
            )
            return composed[0] != character
    return False


def join_token_edges(first: TokenEdge, following: TokenEdge) -> TokenEdge:
    """Compose adjacent leading edges until a lexical boundary is known."""
    if first == "joiners":
        return "boundary" if isinstance(following, _MarkEdge) else following or first
    if isinstance(first, _MarkEdge) and not first.closed and following is not None:
        if isinstance(following, _MarkEdge):
            return _leading_mark_edge(first.marks + following.marks, following.closed)
        return _MarkEdge(first.marks, closed=True)
    return first or following


def extend_token_edge(edge: TokenEdge, text: str) -> TokenEdge:
    """Use the next text chunk only if the captured edge is still open."""
    if edge in (None, "joiners") or isinstance(edge, _MarkEdge) and not edge.closed:
        return join_token_edges(edge, token_edge(text))
    return edge


def token_edge(text: str) -> TokenEdge:
    """Classify a normalized leading edge, retaining joiners for the next chunk."""
    chars = text.lstrip(TOKEN_JOINER_CHARS)
    skipped_joiners = chars != text
    for index, character in enumerate(chars):
        normalized = unicodedata.normalize("NFKC", character)
        stripped = normalized.lstrip(TOKEN_JOINER_CHARS)
        skipped_joiners |= stripped != normalized
        if not stripped:
            continue
        edge = stripped[0]
        if not unicodedata.category(edge).startswith("M"):
            return "word" if _TOKEN_WORD.match(edge) else "boundary"
        return "boundary" if skipped_joiners else _leading_mark_edge(chars[index:])
    return "joiners" if skipped_joiners else None


def trailing_token_context(text: str, previous: str = "") -> str:
    """Keep the suffix needed to classify a normalized trailing token edge."""
    if not text:
        return previous
    end = len(text.rstrip(TOKEN_JOINER_CHARS))
    while end and not unicodedata.normalize("NFKC", text[end - 1]).rstrip(
        TOKEN_JOINER_CHARS
    ):
        end -= 1
    # A composed code point has at most four canonically decomposed characters.
    context = (previous + text[max(0, end - 4) : end])[-4:]
    if end == 0:
        context = previous.rstrip(TOKEN_JOINER_CHARS)
    if end < len(text):
        # One joiner suffices for the lexical edge and as a starter for later marks.
        context += unicodedata.normalize("NFKC", text[-1])[-1]
    return context


def _token_end_is_word(context: str) -> bool:
    normalized = unicodedata.normalize("NFKC", context).rstrip(TOKEN_JOINER_CHARS)
    return bool(normalized and _TOKEN_WORD.match(normalized[-1]))


def starts_in_cut_token(context: str, suffix: str, text: str) -> bool:
    """Check whether retained text continues an omitted word or path prefix."""
    edge = token_edge(text)
    if isinstance(edge, _MarkEdge):
        context += edge.marks
    return (edge != "boundary" and _token_end_is_word(context)) or _joins_path_prefix(
        suffix, text
    )


def _leading_mark_edge(text: str, closed: bool = False) -> _MarkEdge:
    marks: list[str] = []
    counts: dict[int, int] = {}
    mark_starters = 0
    for decomposed in chain.from_iterable(
        unicodedata.normalize("NFKD", character) for character in text
    ):
        if not unicodedata.category(decomposed).startswith("M"):
            return _MarkEdge("".join(marks), closed=True)
        combining_class = unicodedata.combining(decomposed)
        if not combining_class:
            marks.append(decomposed)
            mark_starters += 1
            # At most three marks can compose with the preceding starter.
            # The fourth guarantees a separator even if the others compose.
            if mark_starters == 4:
                return _MarkEdge("".join(marks), closed=True)
            counts.clear()
            continue
        count = counts.get(combining_class, 0)
        # A Unicode composite contains at most three nonstarters. The first
        # uncomposed mark blocks any later mark of the same class.
        if count < 4:
            counts[combining_class] = count + 1
            marks.append(decomposed)
    return _MarkEdge("".join(marks), closed=closed)
