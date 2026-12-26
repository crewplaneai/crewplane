"""Build one bounded selector request and resolve its IDs against frozen Markdown."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import chain, zip_longest
from typing import Literal, NotRequired, TypedDict

from crewplane.version import SCHEMA_VERSION

from .markdown import markdown_lines, parse_markdown
from .models import FrozenModel
from .policy import (
    RECALL_CANDIDATE_CHARS,
    RECALL_REQUEST_CHARS,
    within_compilation_deadline,
)
from .query import MemoryQuery
from .retrieval import RoleRetrieval, fuse_candidates, select_sections
from .sections import MarkdownSection, PreparedMemory
from .selection import MemorySelection, complete_lesson_inputs, lesson_input


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class _Choice(FrozenModel):
    target_id: str
    section_ids: tuple[str, ...]


class _Response(FrozenModel):
    schema_version: str
    selections: tuple[_Choice, ...]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated recall response field.")
    return result


def _response_content(markdown: str) -> str:
    # The verified result also contains the runner's report headings and footer.
    blocks = [
        token
        for token in parse_markdown(markdown, blocks_only=True)
        if token.type == "fence"
    ]
    if len(blocks) != 1 or blocks[0].info.strip() != "crewplane-memory-recall":
        raise ValueError("Expected one fenced crewplane-memory-recall response.")
    block = blocks[0]
    if block.map:
        closing_line = markdown_lines(markdown)[block.map[1] - 1]
        if closing_line.strip().startswith(block.markup):
            return block.content
    raise ValueError("Unclosed recall response fence.")


def _choices(markdown: str) -> dict[str, tuple[str, ...]]:
    content = _response_content(markdown)
    try:
        payload = json.loads(content, object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError("Recall response is too deeply nested.") from exc
    response = _Response.model_validate(payload)
    choices = {item.target_id: item.section_ids for item in response.selections}
    if response.schema_version != SCHEMA_VERSION or len(choices) != len(
        response.selections
    ):
        raise ValueError("Invalid recall schema or repeated target.")
    return choices


def empty_selections(roles: tuple[RoleRetrieval, ...]) -> tuple[MemorySelection, ...]:
    """Return empty selections in role order, using model mode for eligible roles."""
    return tuple(
        select_sections(role, mode="model" if role.eligible else "none")
        for role in roles
    )


class _Target(TypedDict):
    target_id: str
    node_id: str
    role: Literal["executor", "reviewer"]
    item_index: int | None
    inputs: list[int]
    max_records: int
    max_chars: int
    candidate_ids: NotRequired[tuple[str, ...]]


@dataclass(frozen=True)
class RecallRequest:
    """A selector batch with per-target candidate IDs and their frozen section keys.

    Target IDs index the original roles, including gaps for ineligible roles.
    Candidate IDs are local to this batch and shared across targets.
    """

    roles: tuple[RoleRetrieval, ...]
    candidates: str
    membership: dict[str, tuple[str, ...]]
    section_ids: dict[str, str]

    def _indexed_targets(
        self,
    ) -> tuple[dict[tuple[str, str, bool], int], list[_Target]]:
        # Literal collections share the same instructions across items and roles.
        inputs: dict[tuple[str, str, bool], int] = {}
        targets: list[_Target] = []
        for index, role in enumerate(self.roles):
            key = f"t{index}"
            if key not in self.membership:
                continue
            references = []
            for item in role.task_inputs:
                kind = item.source if item.source in {"workflow", "item"} else item.kind
                entry = (kind, item.text, item.joins_previous)
                references.append(inputs.setdefault(entry, len(inputs)))
            target: _Target = {
                "target_id": key,
                "node_id": role.node_id,
                "role": role.role,
                "item_index": role.item_index,
                "inputs": references,
                "max_records": min(5, role.max_records),
                "max_chars": role.max_chars,
            }
            if len(self.membership[key]) < len(self.section_ids):
                target["candidate_ids"] = self.membership[key]
            targets.append(target)
        return inputs, targets

    def variables(self, instruction_chars: int = 0) -> dict[str, str]:
        """Serialize tasks in role order and share inputs by first occurrence.

        Raise ValueError if the shared text alone exceeds the selector budget
        or if the serialized tasks, candidates and instructions exceed it together.
        """
        inputs, targets = self._indexed_targets()
        if sum(len(text) for _, text, _ in inputs) > RECALL_REQUEST_CHARS:
            raise ValueError("The shared recall inputs exceed the selector budget.")
        tasks = _json(
            {
                "inputs": [
                    {"kind": kind, "text": text, "joins_previous": joins}
                    for kind, text, joins in inputs
                ],
                "targets": targets,
            }
        )
        if instruction_chars + len(tasks) + len(self.candidates) > RECALL_REQUEST_CHARS:
            raise ValueError("The complete recall request exceeds the selector budget.")
        return {"memory_tasks": tasks, "memory_candidates": self.candidates}

    def resolve(self, markdown: str) -> tuple[MemorySelection, ...]:
        """Validate the entire response before returning selections in role order.

        Each target must appear once and may choose only distinct IDs offered
        to it. Invalid responses raise ValueError. Each role's choices are
        considered in model order, subject to duplicate and budget checks.
        """
        choices = _choices(markdown)
        if choices.keys() != self.membership.keys():
            raise ValueError("Recall must cover exactly the supplied task roles.")
        for key, ids in choices.items():
            unique_ids = set(ids)
            if len(ids) != len(unique_ids) or not unique_ids.issubset(
                self.membership[key]
            ):
                raise ValueError("Repeated or ineligible recall section.")
        return tuple(
            select_sections(
                role,
                admitted=tuple(self.section_ids[i] for i in choices[f"t{index}"]),
                mode="model",
            )
            if role.eligible
            else select_sections(role)
            for index, role in enumerate(self.roles)
        )


type RankQueries = Callable[
    [PreparedMemory, dict[str, MemoryQuery]],
    tuple[PreparedMemory, dict[str, tuple[str, ...]]],
]


def recall_request(
    roles: tuple[RoleRetrieval, ...],
    rank_queries: RankQueries,
    deadline: float | None = None,
) -> RecallRequest | tuple[MemorySelection, ...]:
    """Build a selector request or return empty selections in role order.

    Offer all checked lessons when they fit. Otherwise, take turns across
    ranked targets, skipping lessons that exceed the remaining budget.
    Return empty selections if no target qualifies or no lesson can be
    offered. Ranking errors and compilation timeouts propagate.
    """
    targets = {
        f"t{i}": role
        for i, role in enumerate(within_compilation_deadline(roles, deadline))
        if role.eligible
    }
    if not targets:
        return empty_selections(roles)
    corpus = roles[0].corpus
    eligible = {
        section.identity: section
        for section in within_compilation_deadline(corpus.sections, deadline)
        if section.checks_complete
    }
    if not eligible:
        return empty_selections(roles)

    full_request = _full_collection_request(roles, targets, eligible)
    if full_request is not None:
        return full_request

    view, rankings = rank_queries(
        corpus, {key: role.query for key, role in targets.items()}
    )
    if view is not corpus:
        roles = tuple(replace(role, corpus=view) for role in roles)
    ranked_ids = _ranked_section_ids(targets, rankings, eligible, deadline)
    return _ranked_request(roles, ranked_ids, eligible, deadline)


def _full_collection_request(
    roles: tuple[RoleRetrieval, ...],
    targets: dict[str, RoleRetrieval],
    eligible: dict[str, MarkdownSection],
) -> RecallRequest | None:
    all_candidates = complete_lesson_inputs(
        ((f"m{i}", section) for i, section in enumerate(eligible.values())),
        RECALL_CANDIDATE_CHARS,
    )
    if all_candidates is None:
        return None
    section_ids = {f"m{i}": key for i, key in enumerate(eligible)}
    membership = dict.fromkeys(targets, tuple(section_ids))
    return RecallRequest(roles, all_candidates, membership, section_ids)


def _ranked_request(
    roles: tuple[RoleRetrieval, ...],
    ranked_ids: dict[str, tuple[str, ...]],
    eligible: dict[str, MarkdownSection],
    deadline: float | None,
) -> RecallRequest | tuple[MemorySelection, ...]:
    entries, aliases = _pack_candidates(ranked_ids, eligible, deadline)
    if not entries:
        return empty_selections(roles)
    membership = {
        target: tuple(aliases[key] for key in keys if key in aliases)
        for target, keys in ranked_ids.items()
    }
    return RecallRequest(
        roles,
        "[" + ",".join(entries) + "]",
        membership,
        {short: full for full, short in aliases.items()},
    )


def _ranked_section_ids(
    targets: dict[str, RoleRetrieval],
    rankings: dict[str, tuple[str, ...]],
    eligible: dict[str, MarkdownSection],
    deadline: float | None,
) -> dict[str, tuple[str, ...]]:
    ranked_ids = {}
    for target, role in within_compilation_deadline(targets.items(), deadline):
        ranks = fuse_candidates(role, rankings[target], ())
        ordered = sorted(ranks, key=lambda rank: (not rank.identifier, rank.lexical))
        ranked_ids[target] = tuple(
            rank.section_id for rank in ordered if rank.section_id in eligible
        )
    return ranked_ids


def _pack_candidates(
    ranked_ids: dict[str, tuple[str, ...]],
    eligible: dict[str, MarkdownSection],
    deadline: float | None,
) -> tuple[list[str], dict[str, str]]:
    # Offer one result per target in turn so a long first list cannot crowd out peers.
    round_robin = chain.from_iterable(zip_longest(*ranked_ids.values()))
    aliases: dict[str, str] = {}
    entries: list[str] = []
    remaining = RECALL_CANDIDATE_CHARS - 2
    for key in within_compilation_deadline(dict.fromkeys(round_robin), deadline):
        if key is None:
            continue
        short_id = f"m{len(entries)}"
        entry = lesson_input(short_id, eligible[key])
        cost = len(entry) + bool(entries)
        if cost <= remaining:
            aliases[key] = short_id
            entries.append(entry)
            remaining -= cost
    return entries, aliases
