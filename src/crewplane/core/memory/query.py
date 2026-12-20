"""Build bounded memory queries from authored and captured context."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate
from typing import Literal, NamedTuple

from pydantic import Field

from . import query_edges as _query_edges
from . import query_lexical as _query_lexical
from .models import FrozenModel, digest_payload
from .policy import MAX_FACETS, MAX_QUERY_CHARS, within_compilation_deadline
from .query_allocation import admitted_terms, character_limits

QUERY_REVISION = 6
LEXICAL_TERM_LIMIT_REASON = "query lexical term limit"

TokenEdge = _query_edges.TokenEdge
STOP_WORDS = _query_lexical.STOP_WORDS
normalize = _query_lexical.normalize
tokens = _query_lexical.tokens
normalized_token_ranges = _query_lexical.normalized_token_ranges
join_token_edges = _query_edges.join_token_edges
extend_token_edge = _query_edges.extend_token_edge
token_edge = _query_edges.token_edge
trailing_token_context = _query_edges.trailing_token_context


class QueryContribution(FrozenModel):
    """Decoded source text with an authored start, join and cut-token flags."""

    kind: Literal["literal", "identifier", "variable", "file", "input"]
    source: str
    text: str
    source_start: int = Field(default=0, strict=True, ge=0)
    joins_previous: bool = Field(default=False, strict=True)
    starts_in_cut_token: bool = Field(default=False, strict=True)
    cut_token: bool = Field(default=False, strict=True)


class CapturedFileContribution(QueryContribution):
    """A file prefix with its original decoded length and bounded tail hints."""

    source_chars: int = Field(strict=True, ge=0)
    tail_start: TokenEdge = None
    tail_context: str = ""
    tail_suffix: str = ""


class QueryRange(FrozenModel):
    """A half-open character range in the original decoded source."""

    source: str
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)


class QueryExclusion(FrozenModel):
    """An omitted source or authored half-open range and the reason it was omitted."""

    source: str
    reason: str
    start: int | None = Field(default=None, strict=True, ge=0)
    end: int | None = Field(default=None, strict=True, ge=0)
    before_contribution: int | None = Field(default=None, strict=True, ge=0)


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
    captured, omitted = _capture_prefixes(contributions, exclusions, deadline)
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


def _capture_prefixes(
    contributions: tuple[QueryContribution, ...],
    exclusions: tuple[QueryExclusion, ...],
    deadline: float | None,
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
    omitted = list(exclusions)
    if exclusions and 0 in limits:
        # Empty and fully truncated contributions leave no entry in the frozen query.
        retained = list(accumulate(map(bool, limits), initial=0))
        omitted = [
            item.model_copy(update={"before_contribution": retained[position]})
            if (position := item.before_contribution) is not None
            else item
            for item in exclusions
        ]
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
        if text and not joins_previous:
            run_start = len(prefixes)
            if previous_context:
                preceding_contexts[run_start] = (previous_context, previous_suffix)
        if text:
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
        if limit < length and (limit or joins_previous):
            _mark_cut_token_end(prefixes, run_start, following[index])
        if limit < length:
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


def _mark_cut_token_end(
    prefixes: list[QueryContribution], run_start: int, edge: TokenEdge
) -> None:
    left = (
        "".join(prefix.text for prefix in prefixes[run_start:])
        if _query_edges.needs_joined_prefix(edge)
        else prefixes[-1].text
    )
    if _query_edges.cuts_token_end(left, edge):
        prefixes[-1] = prefixes[-1].model_copy(update={"cut_token": True})


def _mark_cut_token_starts(
    prefixes: list[QueryContribution], preceding_contexts: dict[int, tuple[str, str]]
) -> None:
    for start, (context, suffix) in preceding_contexts.items():
        end = start + 1
        while end < len(prefixes) and prefixes[end].joins_previous:
            end += 1
        right = "".join(prefix.text for prefix in prefixes[start:end])
        if _query_edges.starts_in_cut_token(context, suffix, right):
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
        _query_lexical.normalized_token_matches("".join(parts), cut_offsets), deadline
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
        for start, end, omitted in _query_lexical.token_omission_spans(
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
        for start, end in _query_lexical.omitted_term_ranges(source_spans)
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
    return _CapturedLexicalTerms(
        terms=retained_terms,
        identifiers=tuple(term for term in identifiers if term in admitted),
        identifier_only_terms=tuple(
            term for term in retained_terms if term not in authored_terms
        ),
        exclusions=exclusions,
    )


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
