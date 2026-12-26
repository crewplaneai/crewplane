"""Token classification and projection from normalized text to authored ranges."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Collection, Iterator
from itertools import accumulate
from operator import itemgetter
from typing import NamedTuple

STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "can",
        "do",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "should",
        "that",
        "the",
        "their",
        "then",
        "this",
        "to",
        "use",
        "was",
        "we",
        "were",
        "will",
        "with",
        "you",
        "your",
    ]
)
TOKEN_PATTERN = re.compile(
    r"(?:(?:\.\.?[/\\])+|[/\\])?\.?[\w]+(?:[./:\\-]+[\w]+)*"
    r"|(?P<prefix_only>(?:\.\.?[/\\])+)",
    re.UNICODE,
)
TOKEN_JOINER_CHARS = "./:\\-"
_TOKEN_JOINERS = re.compile(f"[{re.escape(TOKEN_JOINER_CHARS)}]*")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z\d])(?=[A-Z])")
_COMPONENT = re.compile(r"[^\W_]+")


def normalize(value: str) -> str:
    """Fold NFKC text for lexical comparisons without changing the authored text."""
    return unicodedata.normalize("NFKC", value).casefold()


def tokens(
    value: str,
    include_simple_identifiers: bool = False,
    cut_offsets: Collection[int] = (),
    explicit_identifiers: Collection[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return distinct terms and identifiers in first-seen order.

    Terms include identifier components but omit stop words. In authored text,
    cut offsets mark exposed edges of retained runs, not positions to split.
    After NFKC projection, edge checks account for combining marks and joiners
    when rejecting an incomplete token.
    """
    terms: dict[str, None] = {}
    identifiers: dict[str, None] = {}
    words = (
        (token for token, _, _ in normalized_token_ranges(value, cut_offsets))
        if cut_offsets
        else (
            match.group()
            for match in TOKEN_PATTERN.finditer(unicodedata.normalize("NFKC", value))
            if match.lastgroup != "prefix_only"
        )
    )
    for original in words:
        whole = original.casefold()
        if whole not in STOP_WORDS:
            terms[whole] = None
        if (
            include_simple_identifiers
            or whole in explicit_identifiers
            or re.search(r"[./:\\_\-]|[a-z][A-Z]", original)
        ):
            identifiers[whole] = None
        for component in _component_matches(original):
            term = component[0]
            if term not in STOP_WORDS:
                terms[term] = None
    return tuple(terms), tuple(identifiers)


def _component_matches(token: str) -> Iterator[re.Match[str]]:
    return _COMPONENT.finditer(_CAMEL_BOUNDARY.sub(" ", token).casefold())


def token_omission_spans(
    token: _TokenMatch,
    authored_spans: tuple[tuple[int, int], ...],
    terms: tuple[str, ...],
    admitted: set[str],
) -> Iterator[tuple[int, int, bool]]:
    omitted: Collection[tuple[int, int]] = ()
    if any(term not in admitted for term in terms):
        whole = token.match[0].casefold()
        if whole not in STOP_WORDS and whole not in admitted:
            omitted = authored_spans
        else:
            omitted = sorted(_omitted_component_spans(token, admitted))

    # Admitted text and gaps within a token break runs of consecutive omissions.
    cursor = authored_spans[0][0]
    for start, end in omitted:
        if cursor < start:
            yield cursor, start, False
        if cursor < end:
            yield max(cursor, start), end, True
            cursor = end
    if cursor < authored_spans[-1][1]:
        yield cursor, authored_spans[-1][1], False


def _omitted_component_spans(
    token: _TokenMatch, admitted: set[str]
) -> Iterator[tuple[int, int]]:
    text = token.match[0]
    token_start = token.match.start()
    boundaries = {match.start() for match in _CAMEL_BOUNDARY.finditer(text)}
    folded_offsets = []
    for offset, character in enumerate(text):
        position = token_start + offset
        if offset in boundaries:
            folded_offsets.append((position, 0))
        folded_offsets.extend(
            (position, folded_index)
            for folded_index, _ in enumerate(character.casefold())
        )
    for component in _component_matches(text):
        term = component[0]
        if term in admitted or term in STOP_WORDS:
            continue
        first, first_index = folded_offsets[component.start()]
        last, last_index = folded_offsets[component.end() - 1]
        partial_folds = {}
        for position in {first, last}:
            character = token.match.string[position]
            width = len(character.casefold())
            start = first_index if position == first else 0
            end = last_index + 1 if position == last else width
            if start or end < width:
                partial_folds[position] = _decomposed_fold_slice(character, start, end)
        yield from token.authored_spans((first, last + 1), partial_folds)


def _decomposed_fold_slice(character: str, start: int, end: int) -> tuple[str, str]:
    # Folding can turn a composing mark into its own word character.
    parts = unicodedata.normalize("NFKD", character)
    folded_ends = tuple(accumulate(len(part.casefold()) for part in parts))
    first = bisect_right(folded_ends, start)
    last = bisect_left(folded_ends, end) + 1
    return parts[:first], parts[first:last]


def omitted_term_ranges(
    spans: list[tuple[int, int, bool]],
) -> Iterator[tuple[int, int]]:
    """Group consecutive omissions within a source."""
    run_start = None
    run_end = 0
    for start, end, omitted in spans:
        if run_start is not None and not omitted:
            yield run_start, run_end
            run_start = None
        if omitted:
            if run_start is None:
                run_start, run_end = start, end
            else:
                run_end = max(run_end, end)
    if run_start is not None:
        yield run_start, run_end


def normalized_token_ranges(
    value: str, cut_offsets: Collection[int] = ()
) -> Iterator[tuple[str, int, int]]:
    """Yield each NFKC token and its covering half-open range in the original text."""
    for token in normalized_token_matches(value, cut_offsets):
        spans = tuple(token.authored_spans())
        yield token.match[0], spans[0][0], spans[-1][1]


class _TokenMatch(NamedTuple):
    source: str
    match: re.Match[str]
    ranges: list[tuple[int, int]] | None

    def authored_spans(
        self,
        bounds: tuple[int, int] | None = None,
        partial_folds: dict[int, tuple[str, str]] | None = None,
    ) -> Iterator[tuple[int, int]]:
        start, end = self.match.span() if bounds is None else bounds
        ranges = self.ranges
        if ranges is None:
            yield start, end
            return

        head, tail = ranges[start], ranges[end - 1]
        partial_segments = []
        # Preserve the whole token's original leading segment for indexing.
        if (bounds is not None and start > 0 and ranges[start - 1] == head) or (
            partial_folds and start in partial_folds
        ):
            partial_segments.append(head)
        if tail not in partial_segments and (
            (end < len(ranges) and ranges[end] == tail)
            or (partial_folds and end - 1 in partial_folds)
        ):
            partial_segments.append(tail)

        cursor = head[0]
        for segment in partial_segments:
            left, right = segment
            if right == left + 1:
                continue
            first = bisect_left(ranges, segment)
            last = bisect_right(ranges, segment)
            lower = first if bounds is None else max(first, start)
            upper = min(last, end)
            if cursor < left:
                yield cursor, left
            normalized = self.match.string
            prefix = normalized[first:lower]
            matched = normalized[lower:upper]
            if partial_folds:
                if lower in partial_folds:
                    prefix += partial_folds[lower][0]
                matched = "".join(
                    partial_folds[index][1]
                    if index in partial_folds
                    else normalized[index]
                    for index in range(lower, upper)
                )
            yield from _authored_segment_spans(
                self.source[left:right], prefix, matched, left
            )
            cursor = right
        if cursor < tail[1]:
            yield cursor, tail[1]


def normalized_token_matches(
    value: str, cut_offsets: Collection[int]
) -> Iterator[_TokenMatch]:
    normalized = value
    ranges = None
    if not value.isascii():
        segments = tuple(_normalization_segments(value))
        normalized = "".join(text for text, _, _ in segments)
        ranges = [(start, end) for text, start, end in segments for _ in text]
    cut_starts, cut_ends = _normalized_cut_edges(normalized, ranges, cut_offsets)
    for match in TOKEN_PATTERN.finditer(normalized):
        if match.lastgroup == "prefix_only":
            continue
        start, end = match.span()
        if start in cut_starts:
            continue
        if cut_offsets:
            # A retained separator can still be part of an identifier cut by the budget.
            suffix = _TOKEN_JOINERS.match(normalized, end)
            assert suffix is not None
            if suffix.end() in cut_ends:
                continue
        yield _TokenMatch(value, match, ranges)


def _normalized_cut_edges(
    normalized: str, ranges: list[tuple[int, int]] | None, cut_offsets: Collection[int]
) -> tuple[set[int], set[int]]:
    # Lexical runs separate omitted gaps, so the same offset can flag either edge.
    cut_starts: set[int] = set()
    cut_ends: set[int] = set()
    for cut in cut_offsets:
        start = cut if ranges is None else bisect_left(ranges, cut, key=itemgetter(0))
        left = end = start
        # An omitted mark can change a preceding letter across retained marks.
        while left and unicodedata.category(normalized[left - 1]).startswith("M"):
            left -= 1
        cut_ends.add(left)
        # Leading marks can compose across the cut. Marks after a joiner
        # are lexical separators and end that continuation.
        while end < len(normalized) and unicodedata.category(
            normalized[end]
        ).startswith("M"):
            end += 1
        joiners = _TOKEN_JOINERS.match(normalized, end)
        assert joiners is not None
        cut_starts.update(range(start, joiners.end() + 1))
    return cut_starts, cut_ends


def _authored_segment_spans(
    source: str, prefix: str, matched: str, start: int
) -> Iterator[tuple[int, int]]:
    # Canonical ordering can move an unused mark past a composing one.
    skipped = Counter(unicodedata.normalize("NFKD", prefix))
    remaining = Counter(unicodedata.normalize("NFKD", matched))
    for index, character in enumerate(source, start):
        contributes = False
        for part in unicodedata.normalize("NFKD", character):
            if skipped[part]:
                skipped[part] -= 1
                continue
            if part not in remaining:
                continue
            contributes = True
            remaining[part] -= 1
            if not remaining[part]:
                del remaining[part]
        if contributes:
            yield index, index + 1
        if not remaining:
            return
    raise AssertionError("Normalized text is missing from its source segment.")


def _normalization_segments(value: str) -> Iterator[tuple[str, int, int]]:
    start = 0
    for index in range(1, len(value)):
        character = value[index]
        if unicodedata.category(character).startswith("M"):
            continue
        following = unicodedata.normalize("NFKC", character)[0]
        if unicodedata.combining(following):
            continue
        previous = unicodedata.normalize("NFKC", value[start:index])
        boundary = previous[-1] + following
        # Keep canonical composition, including starter-to-starter Hangul,
        # within one original range; compatibility expansions share that range.
        if unicodedata.normalize("NFKC", boundary) != boundary:
            continue
        yield previous, start, index
        start = index
    if value:
        yield unicodedata.normalize("NFKC", value[start:]), start, len(value)
