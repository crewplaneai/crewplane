"""Build one bounded selector request and resolve its IDs against frozen Markdown."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import chain, zip_longest

from crewplane.version import SCHEMA_VERSION

from .markdown import parse_markdown
from .models import FrozenModel
from .policy import (
    RECALL_CANDIDATE_CHARS,
    RECALL_REQUEST_CHARS,
    within_compilation_deadline,
)
from .query import MemoryQuery
from .retrieval import RoleRetrieval, fuse_candidates, select_sections
from .sections import PreparedMemory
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


def _choices(markdown: str) -> dict[str, tuple[str, ...]]:
    # The verified result also contains the runner's report headings and footer.
    blocks = [
        token
        for token in parse_markdown(markdown, blocks_only=True)
        if token.type == "fence"
    ]
    if len(blocks) != 1 or blocks[0].info.strip() != "crewplane-memory-recall":
        raise ValueError("Expected one fenced crewplane-memory-recall response.")
    block = blocks[0]
    if not block.map or not markdown.splitlines()[block.map[1] - 1].strip().startswith(
        block.markup
    ):
        raise ValueError("Unclosed recall response fence.")
    try:
        payload = json.loads(block.content, object_pairs_hook=_unique_fields)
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
    return tuple(
        select_sections(role, mode="model" if role.eligible else "none")
        for role in roles
    )


@dataclass(frozen=True)
class RecallRequest:
    roles: tuple[RoleRetrieval, ...]
    candidates: str
    membership: dict[str, tuple[str, ...]]
    section_ids: dict[str, str]

    def variables(self, instruction_chars: int = 0) -> dict[str, str]:
        # Literal collections share the same instructions across items and roles.
        inputs: dict[tuple[str, str, bool], int] = {}
        targets = []
        for index, role in enumerate(self.roles):
            key = f"t{index}"
            if key not in self.membership:
                continue
            references = []
            for item in role.task_inputs:
                kind = item.source if item.source in {"workflow", "item"} else item.kind
                entry = (kind, item.text, item.joins_previous)
                references.append(inputs.setdefault(entry, len(inputs)))
            target: dict[str, object] = {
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
        choices = _choices(markdown)
        if choices.keys() != self.membership.keys():
            raise ValueError("Recall must cover exactly the supplied task roles.")
        for key, ids in choices.items():
            if len(ids) != len(set(ids)) or not set(ids).issubset(self.membership[key]):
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
    whole = complete_lesson_inputs(
        ((f"m{i}", section) for i, section in enumerate(eligible.values())),
        RECALL_CANDIDATE_CHARS,
    )
    if whole is not None:
        ids = {f"m{i}": key for i, key in enumerate(eligible)}
        return RecallRequest(roles, whole, dict.fromkeys(targets, tuple(ids)), ids)

    view, rankings = rank_queries(
        corpus, {key: role.query for key, role in targets.items()}
    )
    if view is not corpus:
        roles = tuple(replace(role, corpus=view) for role in roles)
    lists = {}
    for key, role in within_compilation_deadline(targets.items(), deadline):
        ranks = fuse_candidates(role, rankings[key], ())
        lists[key] = tuple(
            r.section_id
            for r in sorted(ranks, key=lambda r: (not r.identifier, r.lexical))
            if r.section_id in eligible
        )
    # Offer one result per target in turn so a long first list cannot crowd out peers.
    ranked = chain.from_iterable(zip_longest(*lists.values()))
    aliases: dict[str, str] = {}
    entries: list[str] = []
    remaining = RECALL_CANDIDATE_CHARS - 2
    for key in within_compilation_deadline(dict.fromkeys(ranked), deadline):
        if key is None:
            continue
        short_id = f"m{len(entries)}"
        entry = lesson_input(short_id, eligible[key])
        cost = len(entry) + bool(entries)
        if cost <= remaining:
            aliases[key] = short_id
            entries.append(entry)
            remaining -= cost
    if not entries:
        return empty_selections(roles)
    membership = {
        target: tuple(aliases[i] for i in keys if i in aliases)
        for target, keys in lists.items()
    }
    return RecallRequest(
        roles,
        "[" + ",".join(entries) + "]",
        membership,
        {short: full for full, short in aliases.items()},
    )
