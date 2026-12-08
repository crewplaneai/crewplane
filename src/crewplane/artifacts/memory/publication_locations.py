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
    """Protected source evidence, using observed spellings for present files.

    In `files`, a `None` value confirms absence; a missing key does not.
    `complete` means the canonical inventory was captured, not that every
    alternate spelling could be verified.
    """

    memory_root: Path
    files: dict[str, SourceFile | None]
    complete: bool = False
    aliases: dict[str, str] = field(default_factory=dict)

    def current_path(self, path: str) -> str:
        """Return the observed spelling of a verified alias, or the input path."""
        return self.aliases.get(path, path)

    def sections_at(self, paths: set[str]) -> dict[str, tuple[MarkdownSection, ...]]:
        """Parse observed paths under a shared budget; leave unavailable ones empty."""
        return _sections_at(self.files, {self.current_path(path) for path in paths})

    def matches_original(self, append: Operation) -> bool:
        """Verify the before-digest, or require confirmed absence if it is None."""
        path = self.current_path(append.path)
        return path in self.files and self.manifest.get(path) == append.before

    def confirmed_append(self, append: Operation) -> str | None:
        """Prefer the verified spelling before considering a unique observed move."""
        path = self.current_path(append.path)
        if self.manifest.get(path) == append.after:
            return path
        return confirmed_append_path(self.manifest, append, self.complete)

    @cached_property
    def manifest(self) -> dict[str, str]:
        """Return the cached digest map of present files, excluding absences."""
        return {
            path: file.sha256 for path, file in self.files.items() if file is not None
        }


def confirmed_append_path(
    manifest: dict[str, str], append: Operation, complete: bool
) -> str | None:
    """Confirm the original path or infer a move from a unique digest match.

    Inferring a move requires an observed append and a complete inventory.
    """
    if manifest.get(append.path) == append.after:
        return append.path
    if append.observed and complete:
        renamed = [path for path, digest in manifest.items() if digest == append.after]
        if len(renamed) == 1:
            return renamed[0]
    return None


def duplicate_path(proposal: Proposal, memory_root: Path) -> str | None:
    """Return an existing-memory duplicate's first path relative to `memory_root`.

    Return None if there is no eligible path or it is lexically outside the
    root. This does not check the filesystem.
    """
    recorded = _recorded_duplicate_path(proposal)
    if recorded is None:
        return None
    return _path_relative_to_memory(recorded, memory_root)


def _recorded_duplicate_path(proposal: Proposal) -> str | None:
    if (
        proposal.disposition == "duplicate"
        and proposal.duplicate_of is None
        and proposal.actual_paths
    ):
        return proposal.actual_paths[0]
    return None


def _path_relative_to_memory(recorded: str, memory_root: Path) -> str | None:
    path = Path(recorded)
    if not path.is_relative_to(memory_root):
        return None
    return path.relative_to(memory_root).as_posix()


def duplicate_assertion(
    proposal: Proposal, link_aliases: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """Return the heading and assertion identity using the intended source and aliases."""
    return (
        proposal.markdown.partition("\n")[0],
        lesson_assertion_meaning(
            Path(proposal.intended_path).name, proposal.markdown, link_aliases
        ),
    )


@dataclass(frozen=True)
class DuplicateLocations:
    """Verify recorded duplicate locations against sections and publication evidence."""

    memory_root: Path
    sections: dict[str, tuple[MarkdownSection, ...]]
    relocation: tuple[str, str] | None = None
    operations: tuple[Operation, ...] = ()
    aliases: dict[str, str] = field(default_factory=dict)

    def verify(self, proposal: Proposal) -> Proposal:
        """Update or clear a recorded existing-memory duplicate; leave others alone."""
        recorded = _recorded_duplicate_path(proposal)
        if recorded is None:
            return proposal
        path = _path_relative_to_memory(recorded, self.memory_root)
        if path is not None and (confirmed := self._confirmed_path(proposal, path)):
            return proposal.model_copy(
                update={"actual_paths": (str(self.memory_root / confirmed),)}
            )
        return proposal.model_copy(update={"actual_paths": ()})

    @cached_property
    def repaired_contents(self) -> dict[str, set[str]]:
        """Cache current section digests by distinct observed path of a repair."""
        repaired_paths = {
            self.aliases.get(op.path, op.path)
            for op in self.operations
            if op.repaired_lessons
        }
        return {
            path: {
                digest_payload(section.content)
                for section in self.sections.get(path, ())
            }
            for path in repaired_paths
        }

    def verify_outcome(self, outcome: LearningOutcome) -> LearningOutcome:
        """Verify existing-memory duplicates, then inherit locations from saved proposals."""
        return outcome.model_copy(
            update={"proposals": tuple(self.verify(p) for p in outcome.proposals)}
        ).with_duplicate_locations()

    @cached_property
    def root_aliases(self) -> dict[str, str]:
        """Return only aliases for spellings of the root memory file."""
        return {
            old: observed
            for old, observed in self.aliases.items()
            if old.casefold() == MEMORY_FILE.casefold()
        }

    def _confirmed_path(self, proposal: Proposal, recorded: str) -> str | None:
        path = self.aliases.get(recorded, recorded)
        heading, meaning = duplicate_assertion(proposal, self.root_aliases)

        def matches_assertion(candidate: str) -> bool:
            return bool(
                find_duplicate_section(
                    self.sections.get(candidate, ()),
                    heading,
                    meaning,
                    proposal.topic,
                    self.root_aliases,
                )
            )

        if matches_assertion(path) or self._matches_repair(proposal.proposal_id, path):
            return path
        if self.relocation is None or self.relocation[0] not in {recorded, path}:
            return None
        destination = self.aliases.get(self.relocation[1], self.relocation[1])
        return destination if matches_assertion(destination) else None

    def _matches_repair(self, proposal_id: str, path: str) -> bool:
        return any(
            digest in self.repaired_contents[path]
            for op in self.operations
            if self.aliases.get(op.path, op.path) == path
            and (digest := op.repaired_lessons.get(proposal_id))
        )


def duplicate_paths(outcome: LearningOutcome, memory_root: Path) -> set[str]:
    """Collect distinct in-root paths recorded for existing-memory duplicates."""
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
    """Refresh recorded duplicates against current files and the baseline identity.

    If no baseline is supplied, use the checkout and directory found at entry.
    If there are no in-root paths to verify, return the outcome unchanged.
    """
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
    """Get protected evidence from the expected checkout and memory directory.

    Prefer a complete snapshot; if capture fails, inspect only the requested
    paths and root spellings. Reject a snapshot from a different identity.
    """
    paths = tuple(dict.fromkeys((*paths, MEMORY_FILE, MEMORY_FILE.lower())))
    if current is None:
        with suppress(OSError, ValueError):
            current = capture_snapshot(project)
    if current is None:
        return _partial_publication_sources(project, checkout, directory, paths)
    if (current.checkout, current.directory) != (checkout, directory):
        return PublicationSources(project / MEMORY_ROOT, {})
    return _complete_publication_sources(project, current, paths)


def _complete_publication_sources(
    project: Path, current: SourceSnapshot, paths: tuple[str, ...]
) -> PublicationSources:
    files: dict[str, SourceFile | None] = {file.path: file for file in current.files}
    aliases = dict(current.root_aliases)
    _reconcile_snapshot_spellings(project, current, paths, files, aliases)
    return PublicationSources(
        current.project_root / MEMORY_ROOT,
        files,
        complete=True,
        aliases=aliases,
    )


def _reconcile_snapshot_spellings(
    project: Path,
    current: SourceSnapshot,
    paths: tuple[str, ...],
    files: dict[str, SourceFile | None],
    aliases: dict[str, str],
) -> None:
    spellings = {path.casefold() for path in files}
    spellings.add(MEMORY_FILE.casefold())
    missing_paths = tuple(
        path
        for path in paths
        if path not in files and path not in aliases and path.casefold() in spellings
    )
    if not missing_paths:
        return
    # Distinguish absence from an occupied spelling on this filesystem.
    with suppress(OSError, ValueError):
        inspected = read_source_files(
            project, current.checkout, current.directory, missing_paths
        )
        for path, protected in inspected.items():
            if protected is None:
                files[path] = None
            elif (alias := current.observed_alias(protected)) is not None:
                aliases[path] = alias.path


def _partial_publication_sources(
    project: Path,
    checkout: tuple[str, ...],
    directory: tuple[int, int],
    paths: tuple[str, ...],
) -> PublicationSources:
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
    return PublicationSources(project / MEMORY_ROOT, observed_files, aliases=aliases)
