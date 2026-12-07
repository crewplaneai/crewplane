"""Verify protected Markdown locations recorded by learning attempts."""

import os
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from crewplane.core.memory.learning import (
    LearningOutcome,
    Proposal,
    find_duplicate_section,
    lesson_assertion_meaning,
)
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .publication_journal import Operation
from .snapshot import (
    SourceFile,
    SourceSnapshot,
    capture_snapshot,
    checkout_identity,
    directory_identity,
    memory_directory,
    read_source_files,
)


@dataclass(frozen=True)
class PublicationSources:
    memory_root: Path
    files: dict[str, SourceFile | None]
    complete: bool = False
    aliases: dict[str, str] = field(default_factory=dict)

    def current_path(self, path: str) -> str:
        return self.aliases.get(path, path)

    def sections_at(self, paths: set[str]) -> dict[str, tuple[MarkdownSection, ...]]:
        return _sections_at(self.files, {self.current_path(path) for path in paths})

    def matches_original(self, append: Operation) -> bool:
        path = self.current_path(append.path)
        return path in self.files and self.manifest.get(path) == append.before

    def confirmed_append(self, append: Operation) -> str | None:
        path = self.current_path(append.path)
        if self.manifest.get(path) == append.after:
            return path
        return confirmed_append_path(self.manifest, append, self.complete)

    @cached_property
    def manifest(self) -> dict[str, str]:
        return {
            path: file.sha256 for path, file in self.files.items() if file is not None
        }


def confirmed_append_path(
    manifest: dict[str, str], append: Operation, complete: bool
) -> str | None:
    if manifest.get(append.path) == append.after:
        return append.path
    if append.observed and complete:
        renamed = [path for path, digest in manifest.items() if digest == append.after]
        if len(renamed) == 1:
            return renamed[0]
    return None


def duplicate_path(proposal: Proposal, memory_root: Path) -> str | None:
    if (
        proposal.disposition != "duplicate"
        or proposal.duplicate_of is not None
        or not proposal.actual_paths
    ):
        return None
    path = Path(proposal.actual_paths[0])
    if not path.is_relative_to(memory_root):
        return None
    return path.relative_to(memory_root).as_posix()


def duplicate_assertion(
    proposal: Proposal, link_aliases: Mapping[str, str] | None = None
) -> tuple[str, str]:
    return (
        proposal.markdown.partition("\n")[0],
        lesson_assertion_meaning(
            Path(proposal.intended_path).name, proposal.markdown, link_aliases
        ),
    )


@dataclass(frozen=True)
class DuplicateLocations:
    memory_root: Path
    sections: dict[str, tuple[MarkdownSection, ...]]
    relocation: tuple[str, str] | None = None
    operations: tuple[Operation, ...] = ()
    aliases: dict[str, str] = field(default_factory=dict)

    def verify(self, proposal: Proposal) -> Proposal:
        if (
            proposal.disposition != "duplicate"
            or proposal.duplicate_of is not None
            or not proposal.actual_paths
        ):
            return proposal
        path = duplicate_path(proposal, self.memory_root)
        if path is not None and (confirmed := self._confirmed_path(proposal, path)):
            return proposal.model_copy(
                update={"actual_paths": (str(self.memory_root / confirmed),)}
            )
        return proposal.model_copy(update={"actual_paths": ()})

    @cached_property
    def repaired_contents(self) -> dict[str, set[str]]:
        return {
            path: {
                digest_payload(section.content)
                for section in self.sections.get(path, ())
            }
            for path in {
                self.aliases.get(op.path, op.path)
                for op in self.operations
                if op.repaired_lessons
            }
        }

    def verify_outcome(self, outcome: LearningOutcome) -> LearningOutcome:
        return outcome.model_copy(
            update={"proposals": tuple(self.verify(p) for p in outcome.proposals)}
        ).with_duplicate_locations()

    @cached_property
    def root_aliases(self) -> dict[str, str]:
        return {
            old: observed
            for old, observed in self.aliases.items()
            if old.casefold() == MEMORY_FILE.casefold()
        }

    def _confirmed_path(self, proposal: Proposal, path: str) -> str | None:
        recorded = path
        path = self.aliases.get(path, path)
        heading, meaning = duplicate_assertion(proposal, self.root_aliases)
        retained = self.sections.get(path, ())
        if find_duplicate_section(
            retained, heading, meaning, proposal.topic, self.root_aliases
        ):
            return path
        for op in self.operations:
            if self.aliases.get(op.path, op.path) != path:
                continue
            if (
                digest := op.repaired_lessons.get(proposal.proposal_id)
            ) and digest in self.repaired_contents[path]:
                return path
        if self.relocation is not None and self.relocation[0] in {recorded, path}:
            destination = self.aliases.get(self.relocation[1], self.relocation[1])
            if find_duplicate_section(
                self.sections.get(destination, ()),
                heading,
                meaning,
                proposal.topic,
                self.root_aliases,
            ):
                return destination
        return None


def duplicate_paths(outcome: LearningOutcome, memory_root: Path) -> set[str]:
    return {path for p in outcome.proposals if (path := duplicate_path(p, memory_root))}


def _sections_at(
    files: dict[str, SourceFile | None], paths: set[str]
) -> dict[str, tuple[MarkdownSection, ...]]:
    sections: dict[str, tuple[MarkdownSection, ...]] = dict.fromkeys(paths, ())
    budget = SectionBudget()
    for path, file in files.items():
        if path in paths and file is not None:
            try:
                sections[file.path] = section_markdown(file.path, file.data, budget)
            except ValueError:
                # An unreadable section leaves its location unverified.
                continue
    return sections


def verify_duplicate_locations(
    project: Path,
    outcome: LearningOutcome,
    baseline: SourceSnapshot | None = None,
) -> LearningOutcome:
    memory_root = project / MEMORY_ROOT
    paths = duplicate_paths(outcome, memory_root)
    if not paths:
        return outcome
    if baseline is None:
        project = project.resolve(strict=True)
        checkout = checkout_identity(project)
        with memory_directory(project) as fd:
            directory = directory_identity(os.fstat(fd))
    else:
        checkout, directory = baseline.checkout, baseline.directory
    intended = {
        Path(p.intended_path).name
        for p in outcome.proposals
        if p.disposition == "duplicate"
    }
    sources = publication_sources(
        project, checkout, directory, (*sorted(paths), *sorted(intended - paths))
    )
    return DuplicateLocations(
        memory_root,
        sources.sections_at(paths),
        aliases=sources.aliases,
    ).verify_outcome(outcome)


def publication_sources(
    project: Path,
    checkout: tuple[str, ...],
    directory: tuple[int, int],
    paths: tuple[str, ...],
    current: SourceSnapshot | None = None,
) -> PublicationSources:
    memory_root = project / MEMORY_ROOT
    paths = tuple(dict.fromkeys((*paths, MEMORY_FILE, MEMORY_FILE.lower())))
    if current is None:
        with suppress(OSError, ValueError):
            current = capture_snapshot(project)
    if current is not None:
        if (current.checkout, current.directory) != (checkout, directory):
            return PublicationSources(memory_root, {})
        complete_files: dict[str, SourceFile | None] = {
            file.path: file for file in current.files
        }
        aliases = dict(current.root_aliases)
        spellings = {path.casefold() for path in complete_files}
        spellings.add(MEMORY_FILE.casefold())
        missing_paths = tuple(
            path
            for path in paths
            if path not in complete_files
            and path not in aliases
            and path.casefold() in spellings
        )
        if missing_paths:
            # Distinguish absence from an occupied spelling on this filesystem.
            with suppress(OSError, ValueError):
                inspected = read_source_files(
                    project, checkout, directory, missing_paths
                )
                for path, protected in inspected.items():
                    if protected is None:
                        complete_files[path] = None
                    elif (alias := current.observed_alias(protected)) is not None:
                        aliases[path] = alias.path
        return PublicationSources(
            current.project_root / MEMORY_ROOT,
            complete_files,
            complete=True,
            aliases=aliases,
        )
    try:
        files = read_source_files(
            project, checkout, directory, paths, include_root_aliases=True
        )
    except (OSError, ValueError):
        files = {}
    aliases = {
        path: file.path
        for path, file in files.items()
        if file is not None and path != file.path
    }
    observed_files = {
        file.path if file is not None else path: file for path, file in files.items()
    }
    return PublicationSources(memory_root, observed_files, aliases=aliases)
