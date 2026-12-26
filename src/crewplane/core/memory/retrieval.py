"""Fuse bounded candidates and pack complete Markdown for one frozen role."""

from dataclasses import dataclass
from typing import Literal

from .lexical import admission_text, lexically_relevant
from .query import MemoryQuery, QueryContribution, tokens
from .scoring import NumericalIdentity
from .sections import MarkdownSection, PreparedMemory
from .selection import CandidateRank, MemorySelection, render_sections


@dataclass(frozen=True)
class RoleRetrieval:
    corpus: PreparedMemory
    node_id: str
    role: Literal["executor", "reviewer"]
    query: MemoryQuery
    max_records: int = 5
    max_chars: int = 8000
    append_after_fragment_count: int = 0
    item_index: int | None = None
    task_inputs: tuple[QueryContribution, ...] = ()

    @property
    def eligible(self) -> bool:
        return bool(self.corpus.sections and (self.task_inputs or self.query.terms))


def fuse_candidates(
    role: RoleRetrieval, lexical: tuple[str, ...], semantic: tuple[str, ...]
) -> tuple[CandidateRank, ...]:
    left = {key: i for i, key in enumerate(lexical[:30], 1)}
    right = {key: i for i, key in enumerate(semantic[:30], 1)}
    explicit_identifiers = {
        term
        for item in role.query.contributions
        if item.kind == "identifier"
        for term in tokens(item.text, include_simple_identifiers=True)[1]
    }
    candidates = []
    for key in left.keys() | right.keys():
        section = role.corpus.by_id[key]
        text = admission_text(section)
        identifiers = set(tokens(text, explicit_identifiers=explicit_identifiers)[1])
        candidates.append(
            CandidateRank(
                section_id=key,
                lexical=left.get(key),
                semantic=right.get(key),
                identifier=bool(identifiers.intersection(role.query.identifiers)),
            )
        )

    def order(rank: CandidateRank) -> tuple[float, str]:
        score = sum(
            1 / (60 + position)
            for position in (rank.lexical, rank.semantic)
            if position
        )
        return -(score + rank.identifier / 61), rank.section_id

    return tuple(sorted(candidates, key=order))


def select_lexical_sections(
    role: RoleRetrieval, candidates: tuple[str, ...], diagnostic: str = ""
) -> MemorySelection:
    ranks = tuple(
        sorted(
            fuse_candidates(role, candidates, ()),
            key=lambda rank: (not rank.identifier, rank.lexical or len(candidates) + 1),
        )
    )
    admitted = tuple(
        rank.section_id
        for rank in ranks
        if lexically_relevant(
            role.corpus.by_id[rank.section_id],
            role.query,
            rank.identifier,
        )
    )
    return select_sections(role, ranks, admitted, "lexical", diagnostic=diagnostic)


def select_sections(
    role: RoleRetrieval,
    ranks: tuple[CandidateRank, ...] = (),
    admitted: tuple[str, ...] = (),
    mode: Literal["none", "model", "lexical", "hybrid", "hybrid_reranked"] = "none",
    identity: NumericalIdentity | None = None,
    diagnostic: str = "",
) -> MemorySelection:
    chosen: list[MarkdownSection] = []
    duplicates: list[str] = []
    budget: list[str] = []
    matcher = role.corpus.lesson_matcher
    selected_advice: set[str] = set()
    incomplete: set[str] = set()
    for key in admitted:
        section = role.corpus.by_id[key]
        if not section.checks_complete:
            incomplete.add(key)
            continue
        advice = matcher.advice_key(section)
        if advice in selected_advice:
            duplicates.append(key)
        elif (
            len(chosen) >= min(5, role.max_records)
            or len(render_sections((*chosen, section))) > role.max_chars
        ):
            budget.append(key)
        else:
            chosen.append(section)
            selected_advice.add(advice)
    return MemorySelection(
        node_id=role.node_id,
        item_index=role.item_index,
        role=role.role,
        query=role.query,
        max_records=role.max_records,
        max_chars=role.max_chars,
        append_after_fragment_count=role.append_after_fragment_count,
        snapshot_id=role.corpus.snapshot_id,
        memory_status=role.corpus.status,
        retrieval_mode=mode,
        lexical_engine=role.corpus.engine,
        diagnostic=" ".join(filter(None, (role.corpus.diagnostic, diagnostic))),
        numerical_identity=identity,
        selected=tuple(chosen),
        rendered=render_sections(tuple(chosen)),
        ranks=ranks,
        rejected=tuple(
            r.section_id
            for r in ranks
            if (r.section_id not in admitted or r.section_id in incomplete)
            and r.rerank_omission is None
            and not r.rerank_cap_excluded
        ),
        duplicates=tuple(duplicates),
        budget_exclusions=tuple(budget),
    )
