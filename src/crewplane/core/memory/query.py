from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Collection, Iterator
from itertools import accumulate
from operator import itemgetter
from typing import Literal, NamedTuple

from pydantic import Field

from .models import FrozenModel, digest_payload
from .policy import MAX_FACETS, MAX_QUERY_CHARS, within_compilation_deadline
from .query_allocation import admitted_terms, character_limits

QUERY_REVISION = 6
LEXICAL_TERM_LIMIT_REASON = "query lexical term limit"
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
_TOKEN = re.compile(
    r"(?:(?:\.\.?[/\\])+|[/\\])?\.?[\w]+(?:[./:\\-]+[\w]+)*"
    r"|(?P<prefix_only>(?:\.\.?[/\\])+)",
    re.UNICODE,
)
_TOKEN_WORD = re.compile(r"\w")
_TOKEN_JOINER_CHARS = "./:\\-"
_TOKEN_JOINERS = re.compile(f"[{re.escape(_TOKEN_JOINER_CHARS)}]*")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z\d])(?=[A-Z])")
_COMPONENT = re.compile(r"[^\W_]+")


class _MarkEdge(NamedTuple):
    marks: str
    closed: bool


type TokenEdge = Literal["word", "boundary", "joiners"] | _MarkEdge | None


class QueryContribution(FrozenModel):
    """A source range with an optional authored join to the preceding range."""

    kind: Literal["literal", "identifier", "variable", "file", "input"]
    source: str
    text: str
    source_start: int = Field(default=0, strict=True, ge=0)
    joins_previous: bool = Field(default=False, strict=True)
    starts_in_cut_token: bool = Field(default=False, strict=True)
    cut_token: bool = Field(default=False, strict=True)


class CapturedFileContribution(QueryContribution):
    """A bounded file prefix with its original decoded length, used only in capture."""

    source_chars: int = Field(strict=True, ge=0)
    tail_start: TokenEdge = None
    tail_context: str = ""
    tail_suffix: str = ""


class QueryRange(FrozenModel):
    source: str
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)


class QueryExclusion(FrozenModel):
    source: str
    reason: str
    start: int | None = Field(default=None, strict=True, ge=0)
    end: int | None = Field(default=None, strict=True, ge=0)


class QueryFacet(FrozenModel):
    facet_id: str
    text: str
    ranges: tuple[QueryRange, ...]
    terms: tuple[str, ...]
    identifiers: tuple[str, ...]


class MemoryQuery(FrozenModel):
    policy_revision: int = Field(default=QUERY_REVISION, strict=True)
    text: str = ""
    facets: tuple[QueryFacet, ...] = ()
    terms: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()
    identifier_only_terms: tuple[str, ...] = ()
    contributions: tuple[QueryContribution, ...] = ()
    exclusions: tuple[QueryExclusion, ...] = ()
    examined_chars: int = Field(default=0, strict=True, ge=0, le=MAX_QUERY_CHARS)

    @property
    def task_terms(self) -> frozenset[str]:
        return frozenset(self.terms).difference(self.identifier_only_terms)

    def semantic_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude={"exclusions", "examined_chars"})

    def identifiers_for_facets(self, facets: tuple[QueryFacet, ...]) -> tuple[str, ...]:
        retained = {term for facet in facets for term in facet.identifiers}
        ranges = {
            (span.source, span.start, span.end)
            for facet in facets
            for span in facet.ranges
        }
        # Only literal prose can split a facet, so an explicit identifier has one complete range.
        for item in self.contributions:
            if (
                item.kind == "identifier"
                and (item.source, item.source_start, item.source_start + len(item.text))
                in ranges
            ):
                cut_offsets = tuple(_token_cuts(item, 0, len(item.text)))
                retained.update(
                    tokens(
                        item.text,
                        include_simple_identifiers=True,
                        cut_offsets=cut_offsets,
                    )[1]
                )
        return tuple(term for term in self.identifiers if term in retained)


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def tokens(
    value: str,
    include_simple_identifiers: bool = False,
    cut_offsets: Collection[int] = (),
    explicit_identifiers: Collection[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    terms: dict[str, None] = {}
    identifiers: dict[str, None] = {}
    words = (
        (token for token, _, _ in normalized_token_ranges(value, cut_offsets))
        if cut_offsets
        else (
            match.group()
            for match in _TOKEN.finditer(unicodedata.normalize("NFKC", value))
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


def build_query(
    contributions: tuple[QueryContribution, ...],
    exclusions: tuple[QueryExclusion, ...] = (),
    deadline: float | None = None,
) -> MemoryQuery:
    captured, character_exclusions = _capture_prefixes(contributions, deadline)
    terms, identifiers, identifier_only, term_exclusions = _captured_lexical_terms(
        captured, deadline
    )
    facets = _facets(captured, set(terms))
    return MemoryQuery(
        text="".join(facet.text for facet in facets),
        facets=facets,
        terms=terms,
        identifiers=identifiers,
        identifier_only_terms=identifier_only,
        contributions=captured,
        exclusions=(*exclusions, *character_exclusions, *term_exclusions),
        examined_chars=sum(len(item.text) for item in captured),
    )


def _capture_prefixes(
    contributions: tuple[QueryContribution, ...], deadline: float | None
) -> tuple[tuple[QueryContribution, ...], list[QueryExclusion]]:
    lengths = [
        item.source_chars
        if isinstance(item, CapturedFileContribution)
        else len(item.text)
        for item in contributions
    ]
    limits = character_limits(
        [len(item.text) for item in contributions],
        [_contribution_class(item) for item in contributions],
    )
    truncated = limits != lengths
    following = (
        _following_token_edges(contributions, limits, deadline) if truncated else ()
    )
    prefixes: list[QueryContribution] = []
    omitted: list[QueryExclusion] = []
    preceding_contexts: dict[int, tuple[str, str]] = {}
    run_start = 0
    previous_complete = False
    previous_context = ""
    previous_suffix = ""
    for index, (item, limit, length) in enumerate(
        within_compilation_deadline(
            zip(contributions, limits, lengths, strict=True), deadline
        )
    ):
        if not item.joins_previous:
            previous_context = ""
            previous_suffix = ""
        joins_previous = previous_complete and item.joins_previous
        text = item.text[:limit]
        if text:
            if not joins_previous:
                run_start = len(prefixes)
                if previous_context:
                    preceding_contexts[run_start] = (previous_context, previous_suffix)
            prefixes.append(
                QueryContribution(
                    kind=item.kind,
                    source=item.source,
                    source_start=item.source_start,
                    text=text,
                    joins_previous=joins_previous
                    and not prefixes[-1].text[-1].isspace()
                    and not text[0].isspace(),
                    starts_in_cut_token=item.starts_in_cut_token,
                    cut_token=item.cut_token,
                )
            )
        previous_complete = (
            limit == length and not item.cut_token if length else joins_previous
        )
        if limit < length:
            if limit or joins_previous:
                edge = following[index]
                left = (
                    "".join(prefix.text for prefix in prefixes[run_start:])
                    if edge == "word" or isinstance(edge, _MarkEdge)
                    else prefixes[-1].text
                )
                if _cuts_token_end(left, edge):
                    prefixes[-1] = prefixes[-1].model_copy(update={"cut_token": True})
            omitted.append(
                QueryExclusion(
                    source=item.source,
                    reason="query character limit",
                    start=item.source_start + limit,
                    end=item.source_start + length,
                )
            )
        if truncated:
            previous_context = trailing_token_context(item.text, previous_context)
            if isinstance(item, CapturedFileContribution):
                previous_context = trailing_token_context(
                    item.tail_context, previous_context
                )
            tail_suffix = (
                item.tail_suffix if isinstance(item, CapturedFileContribution) else ""
            )
            previous_suffix = (previous_suffix + item.text[-2:] + tail_suffix)[-2:]
    _mark_cut_token_starts(prefixes, preceding_contexts)
    return tuple(prefixes), omitted


def _mark_cut_token_starts(
    prefixes: list[QueryContribution], preceding_contexts: dict[int, tuple[str, str]]
) -> None:
    for start, (context, suffix) in preceding_contexts.items():
        end = start + 1
        while end < len(prefixes) and prefixes[end].joins_previous:
            end += 1
        right = "".join(prefix.text for prefix in prefixes[start:end])
        edge = token_edge(right)
        if isinstance(edge, _MarkEdge):
            context += edge.marks
        if (edge != "boundary" and _token_end_is_word(context)) or _joins_path_prefix(
            suffix, right
        ):
            prefixes[start] = prefixes[start].model_copy(
                update={"starts_in_cut_token": True}
            )


def _following_token_edges(
    contributions: tuple[QueryContribution, ...],
    limits: list[int],
    deadline: float | None,
) -> tuple[TokenEdge, ...]:
    # Walk backward so a separator-only tail can look past adjacent substitutions.
    edges: list[TokenEdge] = []
    following: TokenEdge = None
    for item, limit in within_compilation_deadline(
        zip(reversed(contributions), reversed(limits), strict=True), deadline
    ):
        tail_start = (
            item.tail_start if isinstance(item, CapturedFileContribution) else None
        )
        edge = join_token_edges(
            token_edge(item.text[limit:]), join_token_edges(tail_start, following)
        )
        edges.append(edge)
        following = (
            join_token_edges(token_edge(item.text[:limit]), edge)
            if item.joins_previous
            else None
        )
    return tuple(reversed(edges))


def _joins_path_prefix(suffix: str, text: str) -> bool:
    prefix = unicodedata.normalize("NFKC", suffix)[-2:]
    if not prefix.endswith((".", "/", "\\")):
        return False
    normalized = prefix + unicodedata.normalize("NFKC", text)
    return any(
        match is not None
        and match.lastgroup != "prefix_only"
        and match.end() > len(prefix)
        for match in (_TOKEN.match(normalized, start) for start in range(len(prefix)))
    )


def _cuts_token_end(text: str, following: TokenEdge) -> bool:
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
    if first == "joiners":
        return "boundary" if isinstance(following, _MarkEdge) else following or first
    if isinstance(first, _MarkEdge) and not first.closed and following is not None:
        if isinstance(following, _MarkEdge):
            return _leading_mark_edge(first.marks + following.marks, following.closed)
        return _MarkEdge(first.marks, closed=True)
    return first or following


def extend_token_edge(edge: TokenEdge, text: str) -> TokenEdge:
    if edge in (None, "joiners") or isinstance(edge, _MarkEdge) and not edge.closed:
        return join_token_edges(edge, token_edge(text))
    return edge


def token_edge(text: str) -> TokenEdge:
    """Classify a normalized leading edge, retaining joiners for the next chunk."""
    chars = text.lstrip(_TOKEN_JOINER_CHARS)
    skipped_joiners = chars != text
    for index, character in enumerate(chars):
        normalized = unicodedata.normalize("NFKC", character)
        stripped = normalized.lstrip(_TOKEN_JOINER_CHARS)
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
    end = len(text.rstrip(_TOKEN_JOINER_CHARS))
    while end and not unicodedata.normalize("NFKC", text[end - 1]).rstrip(
        _TOKEN_JOINER_CHARS
    ):
        end -= 1
    # A composed code point has at most four canonically decomposed characters.
    context = (previous + text[max(0, end - 4) : end])[-4:]
    if end == 0:
        context = previous.rstrip(_TOKEN_JOINER_CHARS)
    if end < len(text):
        # One joiner suffices for the lexical edge and as a starter for later marks.
        context += unicodedata.normalize("NFKC", text[-1])[-1]
    return context


def _token_end_is_word(context: str) -> bool:
    normalized = unicodedata.normalize("NFKC", context).rstrip(_TOKEN_JOINER_CHARS)
    return bool(normalized and _TOKEN_WORD.match(normalized[-1]))


def _leading_mark_edge(text: str, closed: bool = False) -> _MarkEdge:
    marks: list[str] = []
    counts: dict[int, int] = {}
    mark_starters = 0
    for character in text:
        for decomposed in unicodedata.normalize("NFKD", character):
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


def _token_cuts(
    item: QueryContribution, start: int | None, end: int | None
) -> Iterator[int]:
    if item.starts_in_cut_token and start is not None:
        yield start
    if item.cut_token and end is not None:
        yield end


def _captured_lexical_terms(
    captured: tuple[QueryContribution, ...], deadline: float | None
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], list[QueryExclusion]]:
    parts = [item.text if item.joins_previous else " " + item.text for item in captured]
    ends = tuple(accumulate(map(len, parts)))
    starts = [end - len(item.text) for end, item in zip(ends, captured, strict=True)]
    found: list[dict[str, None]] = [{} for _ in captured]
    identifiers: dict[str, None] = {}
    token_terms = []
    cut_offsets = {
        cut
        for item, start, end in zip(captured, starts, ends, strict=True)
        for cut in _token_cuts(item, start, end)
    }
    for token in within_compilation_deadline(
        _normalized_token_matches("".join(parts), cut_offsets), deadline
    ):
        authored_spans = tuple(token.authored_spans())
        owner = bisect_right(ends, authored_spans[0][0])
        terms, token_ids = tokens(token.match[0], captured[owner].kind == "identifier")
        found[owner].update(dict.fromkeys(terms))
        identifiers.update(dict.fromkeys(token_ids))
        token_terms.append((token, authored_spans, terms))

    admitted = admitted_terms(
        [tuple(terms) for terms in found],
        [_contribution_class(item) for item in captured],
    )
    spans: list[list[tuple[int, int, bool]]] = [[] for _ in captured]
    for token, authored_spans, terms in within_compilation_deadline(
        token_terms, deadline
    ):
        for start, end, omitted in _token_omission_spans(
            token, authored_spans, terms, admitted
        ):
            for index in range(
                bisect_right(ends, start), bisect_right(ends, end - 1) + 1
            ):
                source_start = starts[index]
                left = max(start, source_start) - source_start
                right = min(end, ends[index]) - source_start
                spans[index].append((left, right, omitted))
    exclusions = [
        QueryExclusion(
            source=item.source,
            reason=LEXICAL_TERM_LIMIT_REASON,
            start=item.source_start + start,
            end=item.source_start + end,
        )
        for item, source_spans in within_compilation_deadline(
            zip(captured, spans, strict=True), deadline
        )
        for start, end in _omitted_term_ranges(source_spans)
    ]
    authored_terms = {
        term
        for item, terms in zip(captured, found, strict=True)
        if item.kind != "identifier"
        for term in terms
        if term in admitted
    }
    retained_terms = tuple(
        dict.fromkeys(term for terms in found for term in terms if term in admitted)
    )
    return (
        retained_terms,
        tuple(term for term in identifiers if term in admitted),
        tuple(term for term in retained_terms if term not in authored_terms),
        exclusions,
    )


def _token_omission_spans(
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


def _omitted_term_ranges(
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
    """Yield each NFKC token with its half-open range in the original text."""
    for token in _normalized_token_matches(value, cut_offsets):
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


def _normalized_token_matches(
    value: str, cut_offsets: Collection[int]
) -> Iterator[_TokenMatch]:
    normalized = value
    ranges = None
    if not value.isascii():
        segments = tuple(_normalization_segments(value))
        normalized = "".join(text for text, _, _ in segments)
        ranges = [(start, end) for text, start, end in segments for _ in text]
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
    for match in _TOKEN.finditer(normalized):
        if match.lastgroup != "prefix_only":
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
            elif part in remaining:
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


def _contribution_class(item: QueryContribution) -> int:
    if item.kind in {"literal", "identifier"}:
        return 0
    return 2 if item.kind == "file" else 1


def _facets(
    captured: tuple[QueryContribution, ...],
    admitted: set[str],
) -> tuple[QueryFacet, ...]:
    ends: list[int] = []
    offset = 0
    for item in captured:
        if item.kind == "literal":
            ends.extend(
                offset + match.end()
                for match in re.finditer(r"[.!?](?:\s+)|\n\s*\n", item.text)
            )
        offset += len(item.text)
    if not ends or ends[-1] != offset:
        ends.append(offset)
    segments = [
        (start, end)
        for start, end in zip([0, *ends[:-1]], ends, strict=True)
        if end > start
    ]
    if not segments:
        return ()
    count = min(MAX_FACETS, len(segments))
    base, extra = divmod(len(segments), count)
    facets = []
    cursor = 0
    for index in range(count):
        width = base + (index < extra)
        start, end = segments[cursor][0], segments[cursor + width - 1][1]
        cursor += width
        runs, ranges = _facet_content(captured, start, end)
        facet_text = " ".join(text for text, _ in runs)
        terms: dict[str, None] = {}
        identifiers: dict[str, None] = {}
        for text, cut_offsets in runs:
            run_terms, run_identifiers = tokens(text, cut_offsets=cut_offsets)
            terms.update(dict.fromkeys(run_terms))
            identifiers.update(dict.fromkeys(run_identifiers))
        facets.append(
            QueryFacet(
                facet_id=digest_payload(
                    {
                        "text": facet_text,
                        "ranges": [item.model_dump() for item in ranges],
                    }
                ),
                text=facet_text,
                ranges=ranges,
                terms=tuple(term for term in terms if term in admitted),
                identifiers=tuple(term for term in identifiers if term in admitted),
            )
        )
    return tuple(facets)


def _facet_content(
    captured: tuple[QueryContribution, ...],
    start: int,
    end: int,
) -> tuple[list[tuple[str, set[int]]], tuple[QueryRange, ...]]:
    runs: list[tuple[str, set[int]]] = []
    parts: list[str] = []
    ranges = []
    cut_offsets: set[int] = set()
    offset = 0
    text_length = 0
    for item in captured:
        left, right = max(start, offset), min(end, offset + len(item.text))
        if right > left:
            part = item.text[left - offset : right - offset]
            if (
                parts
                and not item.joins_previous
                and not (parts[-1][-1].isspace() or part[0].isspace())
            ):
                runs.append(("".join(parts), cut_offsets))
                parts.clear()
                cut_offsets = set()
                text_length = 0
            cut_offsets.update(
                _token_cuts(
                    item,
                    text_length if left == offset else None,
                    text_length + len(part)
                    if right == offset + len(item.text)
                    else None,
                )
            )
            parts.append(part)
            text_length += len(part)
            ranges.append(
                QueryRange(
                    source=item.source,
                    start=item.source_start + left - offset,
                    end=item.source_start + right - offset,
                )
            )
        offset += len(item.text)
    runs.append(("".join(parts), cut_offsets))
    return runs, tuple(ranges)
