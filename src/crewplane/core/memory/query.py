"""Build bounded memory queries from authored and captured context."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate
from typing import NamedTuple

from pydantic import Field

from . import query_allocation as _query_allocation
from . import query_capture as _query_capture
from . import query_edges as _query_edges
from . import query_lexical as _query_lexical
from .models import FrozenModel, digest_payload
from .policy import MAX_FACETS, MAX_QUERY_CHARS, within_compilation_deadline

QUERY_REVISION = 6
LEXICAL_TERM_LIMIT_REASON = "query lexical term limit"

admitted_terms = _query_allocation.admitted_terms
character_limits = _query_allocation.character_limits
QueryContribution = _query_capture.QueryContribution
CapturedFileContribution = _query_capture.CapturedFileContribution
QueryExclusion = _query_capture.QueryExclusion
TokenEdge = _query_edges.TokenEdge
STOP_WORDS = _query_lexical.STOP_WORDS
normalize = _query_lexical.normalize
tokens = _query_lexical.tokens
normalized_token_ranges = _query_lexical.normalized_token_ranges
join_token_edges = _query_edges.join_token_edges
extend_token_edge = _query_edges.extend_token_edge
token_edge = _query_edges.token_edge
trailing_token_context = _query_edges.trailing_token_context


class QueryRange(FrozenModel):
    """A half-open character range in the original decoded source."""

    source: str
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)


class QueryFacet(FrozenModel):
    """A query slice with authored ranges and first-seen admitted lexical terms."""

    facet_id: str
    text: str
    ranges: tuple[QueryRange, ...]
    terms: tuple[str, ...]
    identifiers: tuple[str, ...]


class MemoryQuery(FrozenModel):
    """Captured context with stable lexical admission and diagnostics kept separately."""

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
        """Return admitted terms also present outside identifier-only contributions."""
        return frozenset(self.terms).difference(self.identifier_only_terms)

    def semantic_payload(self) -> dict[str, object]:
        """Serialize the frozen query without exclusions or character accounting."""
        return self.model_dump(mode="json", exclude={"exclusions", "examined_chars"})

    def identifiers_for_facets(self, facets: tuple[QueryFacet, ...]) -> tuple[str, ...]:
        """Filter identifiers to the retained facets without changing their order."""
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


def build_query(
    contributions: tuple[QueryContribution, ...],
    exclusions: tuple[QueryExclusion, ...] = (),
    deadline: float | None = None,
) -> MemoryQuery:
    """Capture bounded prefixes and freeze the facets and admitted terms in source order."""
    captured, omitted = _query_capture.capture_prefixes(
        contributions, exclusions, deadline
    )
    lexical = _captured_lexical_terms(captured, deadline)
    facets = _facets(captured, set(lexical.terms))
    return MemoryQuery(
        text="".join(facet.text for facet in facets),
        facets=facets,
        terms=lexical.terms,
        identifiers=lexical.identifiers,
        identifier_only_terms=lexical.identifier_only_terms,
        contributions=captured,
        exclusions=(*omitted, *lexical.exclusions),
        examined_chars=sum(len(item.text) for item in captured),
    )


def _token_cuts(
    item: QueryContribution, start: int | None, end: int | None
) -> Iterator[int]:
    if item.starts_in_cut_token and start is not None:
        yield start
    if item.cut_token and end is not None:
        yield end


class _CapturedLexicalTerms(NamedTuple):
    terms: tuple[str, ...]
    identifiers: tuple[str, ...]
    identifier_only_terms: tuple[str, ...]
    exclusions: list[QueryExclusion]


def _captured_lexical_terms(
    captured: tuple[QueryContribution, ...], deadline: float | None
) -> _CapturedLexicalTerms:
    scan = _scan_lexical_terms(captured, deadline)
    admitted = admitted_terms(
        [tuple(terms) for terms in scan.found],
        [_query_capture.contribution_class(item) for item in captured],
    )
    spans = _project_omissions(scan, admitted, deadline)
    exclusions = _lexical_exclusions(captured, spans, deadline)

    retained: dict[str, None] = {}
    non_identifier_terms: set[str] = set()
    for item, terms in zip(captured, scan.found, strict=True):
        for term in terms:
            if term not in admitted:
                continue
            retained[term] = None
            if item.kind != "identifier":
                non_identifier_terms.add(term)
    return _CapturedLexicalTerms(
        terms=tuple(retained),
        identifiers=tuple(term for term in scan.identifiers if term in admitted),
        identifier_only_terms=tuple(
            term for term in retained if term not in non_identifier_terms
        ),
        exclusions=exclusions,
    )


type _TokenTerms = tuple[
    _query_lexical._TokenMatch, tuple[tuple[int, int], ...], tuple[str, ...]
]


class _LexicalScan(NamedTuple):
    starts: list[int]
    ends: tuple[int, ...]
    found: list[dict[str, None]]
    identifiers: dict[str, None]
    token_terms: list[_TokenTerms]


def _scan_lexical_terms(
    captured: tuple[QueryContribution, ...], deadline: float | None
) -> _LexicalScan:
    parts = [item.text if item.joins_previous else " " + item.text for item in captured]
    ends = tuple(accumulate(map(len, parts)))
    starts = [end - len(item.text) for end, item in zip(ends, captured, strict=True)]
    cut_offsets = {
        cut
        for item, start, end in zip(captured, starts, ends, strict=True)
        for cut in _token_cuts(item, start, end)
    }
    found: list[dict[str, None]] = [{} for _ in captured]
    identifiers: dict[str, None] = {}
    token_terms = []
    matches = _query_lexical.normalized_token_matches("".join(parts), cut_offsets)
    for token in within_compilation_deadline(matches, deadline):
        authored_spans = tuple(token.authored_spans())
        owner = bisect_right(ends, authored_spans[0][0])
        terms, token_ids = tokens(token.match[0], captured[owner].kind == "identifier")
        found[owner].update(dict.fromkeys(terms))
        identifiers.update(dict.fromkeys(token_ids))
        token_terms.append((token, authored_spans, terms))
    return _LexicalScan(starts, ends, found, identifiers, token_terms)


type _OmissionSpansByContribution = list[list[tuple[int, int, bool]]]


def _project_omissions(
    scan: _LexicalScan, admitted: set[str], deadline: float | None
) -> _OmissionSpansByContribution:
    """Split joined tokens back into contribution-local authored spans."""
    spans: _OmissionSpansByContribution = [[] for _ in scan.starts]
    for token, authored_spans, terms in within_compilation_deadline(
        scan.token_terms, deadline
    ):
        for start, end, omitted in _query_lexical.token_omission_spans(
            token, authored_spans, terms, admitted
        ):
            first = bisect_right(scan.ends, start)
            last = bisect_right(scan.ends, end - 1)
            for index in range(first, last + 1):
                origin = scan.starts[index]
                left = max(start, origin) - origin
                right = min(end, scan.ends[index]) - origin
                spans[index].append((left, right, omitted))
    return spans


def _lexical_exclusions(
    captured: tuple[QueryContribution, ...],
    spans: _OmissionSpansByContribution,
    deadline: float | None,
) -> list[QueryExclusion]:
    return [
        QueryExclusion(
            source=item.source,
            reason=LEXICAL_TERM_LIMIT_REASON,
            start=item.source_start + start,
            end=item.source_start + end,
        )
        for item, source_spans in within_compilation_deadline(
            zip(captured, spans, strict=True), deadline
        )
        for start, end in _query_lexical.omitted_term_ranges(source_spans)
    ]


def _facets(
    captured: tuple[QueryContribution, ...],
    admitted: set[str],
) -> tuple[QueryFacet, ...]:
    boundaries = _segment_boundaries(captured)
    segments = len(boundaries) - 1
    if not segments:
        return ()
    count = min(MAX_FACETS, segments)
    base, extra = divmod(segments, count)
    facets = []
    cursor = 0
    for index in range(count):
        start = boundaries[cursor]
        cursor += base + (index < extra)
        facets.append(_build_facet(captured, start, boundaries[cursor], admitted))
    return tuple(facets)


def _segment_boundaries(captured: tuple[QueryContribution, ...]) -> list[int]:
    boundaries = [0]
    offset = 0
    for item in captured:
        if item.kind == "literal":
            boundaries.extend(
                offset + match.end()
                for match in re.finditer(r"[.!?](?:\s+)|\n\s*\n", item.text)
            )
        offset += len(item.text)
    if boundaries[-1] != offset:
        boundaries.append(offset)
    return boundaries


def _build_facet(
    captured: tuple[QueryContribution, ...], start: int, end: int, admitted: set[str]
) -> QueryFacet:
    runs, ranges = _facet_content(captured, start, end)
    facet_text = " ".join(text for text, _ in runs)
    terms: dict[str, None] = {}
    identifiers: dict[str, None] = {}
    for text, cut_offsets in runs:
        run_terms, run_identifiers = tokens(text, cut_offsets=cut_offsets)
        terms.update(dict.fromkeys(run_terms))
        identifiers.update(dict.fromkeys(run_identifiers))
    return QueryFacet(
        facet_id=digest_payload(
            {"text": facet_text, "ranges": [item.model_dump() for item in ranges]}
        ),
        text=facet_text,
        ranges=ranges,
        terms=tuple(term for term in terms if term in admitted),
        identifiers=tuple(term for term in identifiers if term in admitted),
    )


type _FacetSlice = tuple[QueryContribution, int, int]
type _FacetRuns = list[tuple[str, set[int]]]


def _facet_content(
    captured: tuple[QueryContribution, ...],
    start: int,
    end: int,
) -> tuple[_FacetRuns, tuple[QueryRange, ...]]:
    slices = tuple(_facet_slices(captured, start, end))
    ranges = tuple(
        QueryRange(
            source=item.source,
            start=item.source_start + left,
            end=item.source_start + right,
        )
        for item, left, right in slices
    )
    return _facet_runs(slices), ranges


def _facet_runs(
    slices: tuple[_FacetSlice, ...],
) -> _FacetRuns:
    """Assemble adjacent text and measure token cuts from each run's start."""
    runs: _FacetRuns = []
    parts: list[str] = []
    cut_offsets: set[int] = set()
    run_length = 0
    for item, left, right in slices:
        part = item.text[left:right]
        if (
            parts
            and not item.joins_previous
            and not parts[-1][-1].isspace()
            and not part[0].isspace()
        ):
            runs.append(("".join(parts), cut_offsets))
            parts.clear()
            cut_offsets = set()
            run_length = 0
        cut_offsets.update(
            _token_cuts(
                item,
                run_length if left == 0 else None,
                run_length + len(part) if right == len(item.text) else None,
            )
        )
        parts.append(part)
        run_length += len(part)
    runs.append(("".join(parts), cut_offsets))
    return runs


def _facet_slices(
    captured: tuple[QueryContribution, ...], start: int, end: int
) -> Iterator[_FacetSlice]:
    """Clip a facet to each contribution and yield offsets within its text."""
    offset = 0
    for item in captured:
        left = max(0, start - offset)
        right = min(len(item.text), end - offset)
        offset += len(item.text)
        if left < right:
            yield item, left, right
