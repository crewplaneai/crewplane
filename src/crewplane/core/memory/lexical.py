"""Bounded in-memory ranking of captured Markdown and its evidence."""

import math
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

from .generated_evidence import generated_lesson_admission_text
from .project import MEMORY_FILE, MEMORY_TITLE
from .query import MemoryQuery, tokens
from .section_scope import without_project_title
from .sections import MarkdownSection


def section_fields(section: MarkdownSection) -> tuple[str, str, str]:
    body, _, evidence = section.content.partition("\nEvidence:")
    return " ".join((*section.headings, section.path)), body, evidence


def admission_text(section: MarkdownSection, root_path: str = MEMORY_FILE) -> str:
    markdown = generated_lesson_admission_text(section.markdown)
    headings, path, scope = section.headings, section.path, section.scope
    if path == root_path:
        path = ""
    if headings[:1] == (MEMORY_TITLE,):
        headings = headings[1:]
        scope = without_project_title(scope)
        markdown = without_project_title(markdown)
    return " ".join((*headings, path, scope, markdown))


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
        return tuple(
            sorted(
                (key for key, score in scores.items() if score > 0),
                key=lambda key: (-scores[key], key),
            )[:30]
        )


def lexically_relevant(
    section: MarkdownSection,
    query: MemoryQuery,
    identifier_match: bool,
    root_path: str = MEMORY_FILE,
) -> bool:
    found = set(tokens(admission_text(section, root_path))[0])
    task_terms = query.task_terms
    return identifier_match or (
        bool(task_terms)
        and len(found.intersection(task_terms)) >= min(len(task_terms), 2)
    )
