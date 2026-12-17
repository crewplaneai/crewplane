"""Bounded in-memory ranking of captured Markdown and its evidence."""

import math
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

from .query import MemoryQuery, tokens
from .sections import MarkdownSection


def section_fields(section: MarkdownSection) -> tuple[str, str, str]:
    # Locations and filing metadata are not advice and must not create matches.
    return "", admission_text(section), ""


def admission_text(section: MarkdownSection) -> str:
    return section.search_text


@dataclass(frozen=True)
class LexicalCorpus:
    sections: tuple[MarkdownSection, ...]

    @cached_property
    def fields(self) -> dict[str, tuple[set[str], ...]]:
        return {
            s.identity: tuple(set(tokens(field)[0]) for field in section_fields(s))
            for s in self.sections
        }

    @cached_property
    def frequency(self) -> Counter[str]:
        return Counter(
            term for fields in self.fields.values() for term in set.union(*fields)
        )

    def rank(self, query: MemoryQuery) -> tuple[str, ...]:
        weights = {
            term: math.log1p(len(self.sections) / (1 + self.frequency[term]))
            for term in query.terms
        }
        scores = {
            key: sum(
                weight * weights[term]
                for field, weight in zip(fields, (4, 2, 0.5), strict=True)
                for term in weights.keys() & field
            )
            for key, fields in self.fields.items()
        }
        # Stable sorting preserves source traversal when lexical scores tie.
        return tuple(
            sorted(
                (key for key, score in scores.items() if score > 0),
                key=lambda key: -scores[key],
            )[:30]
        )


def lexically_relevant(
    section: MarkdownSection,
    query: MemoryQuery,
    identifier_match: bool,
) -> bool:
    found = set(tokens(admission_text(section))[0])
    task_terms = query.task_terms
    return identifier_match or (
        bool(task_terms)
        and len(found.intersection(task_terms)) >= min(len(task_terms), 2)
    )
