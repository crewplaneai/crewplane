"""Allocate memory query prefixes and preserve token boundaries across truncation."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import accumulate
from typing import Literal

from pydantic import Field

from . import query_edges
from .models import FrozenModel
from .policy import within_compilation_deadline
from .query_allocation import character_limits
from .query_edges import TokenEdge, join_token_edges, token_edge, trailing_token_context

_AUTHORED = 0
_DIRECT_INPUT = 1
_FILE = 2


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


class QueryExclusion(FrozenModel):
    """An omitted source or authored half-open range and the reason it was omitted."""

    source: str
    reason: str
    start: int | None = Field(default=None, strict=True, ge=0)
    end: int | None = Field(default=None, strict=True, ge=0)
    before_contribution: int | None = Field(default=None, strict=True, ge=0)


def contribution_class(item: QueryContribution) -> int:
    """Index the shared character and term budgets for this contribution."""
    if item.kind in {"literal", "identifier"}:
        return _AUTHORED
    return _FILE if item.kind == "file" else _DIRECT_INPUT


def capture_prefixes(
    contributions: tuple[QueryContribution, ...],
    exclusions: tuple[QueryExclusion, ...],
    deadline: float | None,
) -> tuple[tuple[QueryContribution, ...], list[QueryExclusion]]:
    """Freeze allocated text in source order and retain authored omission ranges."""
    lengths = [
        item.source_chars
        if isinstance(item, CapturedFileContribution)
        else len(item.text)
        for item in contributions
    ]
    limits = character_limits(
        [len(item.text) for item in contributions],
        [contribution_class(item) for item in contributions],
    )
    following = (
        _following_token_edges(contributions, limits, deadline)
        if limits != lengths
        else ()
    )
    omitted = _remap_exclusions(exclusions, limits)
    allocated = zip(contributions, limits, lengths, strict=True)
    return _capture_runs(
        within_compilation_deadline(allocated, deadline), following, omitted
    )


def _capture_runs(
    allocated: Iterator[tuple[QueryContribution, int, int]],
    following: tuple[TokenEdge, ...],
    omitted: list[QueryExclusion],
) -> tuple[tuple[QueryContribution, ...], list[QueryExclusion]]:
    """Track adjacency across retained prefixes and append character omissions."""
    prefixes: list[QueryContribution] = []
    preceding_contexts: dict[int, tuple[str, str]] = {}
    run_start = 0
    previous_complete = False
    context = ("", "")
    for index, (item, limit, length) in enumerate(allocated):
        if not item.joins_previous:
            context = ("", "")
        joins_previous = previous_complete and item.joins_previous
        text = item.text[:limit]
        if text and not joins_previous:
            run_start = len(prefixes)
            if context[0]:
                preceding_contexts[run_start] = context
        if text:
            previous = prefixes[-1] if joins_previous else None
            prefixes.append(_retained_prefix(item, text, previous))

        previous_complete = (
            limit == length and not item.cut_token if length else joins_previous
        )
        if limit < length:
            if limit or joins_previous:
                _mark_cut_token_end(prefixes, run_start, following[index])
            omitted.append(_character_omission(item, limit, length))
        if following:
            context = _trailing_context(item, context)

    _mark_cut_token_starts(prefixes, preceding_contexts)
    return tuple(prefixes), omitted


def _remap_exclusions(
    exclusions: tuple[QueryExclusion, ...], limits: list[int]
) -> list[QueryExclusion]:
    if not exclusions or 0 not in limits:
        return list(exclusions)
    # Empty and fully truncated contributions leave no entry in the frozen query.
    retained = list(accumulate(map(bool, limits), initial=0))
    return [
        item.model_copy(update={"before_contribution": retained[position]})
        if (position := item.before_contribution) is not None
        else item
        for item in exclusions
    ]


def _retained_prefix(
    item: QueryContribution, text: str, previous: QueryContribution | None
) -> QueryContribution:
    return QueryContribution(
        kind=item.kind,
        source=item.source,
        source_start=item.source_start,
        text=text,
        joins_previous=previous is not None
        and not previous.text[-1].isspace()
        and not text[0].isspace(),
        starts_in_cut_token=item.starts_in_cut_token,
        cut_token=item.cut_token,
    )


def _character_omission(
    item: QueryContribution, limit: int, length: int
) -> QueryExclusion:
    return QueryExclusion(
        source=item.source,
        reason="query character limit",
        start=item.source_start + limit,
        end=item.source_start + length,
    )


def _trailing_context(
    item: QueryContribution, previous: tuple[str, str]
) -> tuple[str, str]:
    context, suffix = previous
    context = trailing_token_context(item.text, context)
    suffix += item.text[-2:]
    if isinstance(item, CapturedFileContribution):
        context = trailing_token_context(item.tail_context, context)
        suffix += item.tail_suffix
    return context, suffix[-2:]


def _mark_cut_token_end(
    prefixes: list[QueryContribution], run_start: int, edge: TokenEdge
) -> None:
    left = (
        "".join(prefix.text for prefix in prefixes[run_start:])
        if query_edges.needs_joined_prefix(edge)
        else prefixes[-1].text
    )
    if query_edges.cuts_token_end(left, edge):
        prefixes[-1] = prefixes[-1].model_copy(update={"cut_token": True})


def _mark_cut_token_starts(
    prefixes: list[QueryContribution], preceding_contexts: dict[int, tuple[str, str]]
) -> None:
    for start, (context, suffix) in preceding_contexts.items():
        end = start + 1
        while end < len(prefixes) and prefixes[end].joins_previous:
            end += 1
        right = "".join(prefix.text for prefix in prefixes[start:end])
        if query_edges.starts_in_cut_token(context, suffix, right):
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
