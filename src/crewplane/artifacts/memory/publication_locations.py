"""Verify protected Markdown locations recorded by learning attempts."""

import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import (
    LearningOutcome,
    Proposal,
)
from crewplane.core.memory.lesson_comparison import SectionRevision
from crewplane.core.memory.lesson_matcher import LessonMatcher
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .publication_append_evidence import same_lesson_evidence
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

type PublicationView = SourceSnapshot | Literal["partial"]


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
    resolve_alias: Callable[[str], str | None] | None = None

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

    def operation_path(self, operation: Operation) -> str:
        """Use a verified rename only for operations that publish lesson content."""
        if operation.stage in {"append", "update", "copy"}:
            return self.confirmed_append(operation) or self.current_path(operation.path)
        return self.current_path(operation.path)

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


@dataclass(frozen=True)
class PublicationLocations:
    """Verify saved, duplicate and conflicting lessons against published Markdown."""

    memory_root: Path
    sections: dict[str, tuple[MarkdownSection, ...]]
    relocations: dict[str, str] = field(default_factory=dict)
    operations: tuple[Operation, ...] = ()
    aliases: dict[str, str] = field(default_factory=dict)
    rewrites: dict[tuple[str, str], str] = field(default_factory=dict)
    resolve_alias: Callable[[str], str | None] | None = None

    def verify(self, proposal: Proposal) -> Proposal:
        """Refresh report locations without changing the extractor's comparison."""
        if proposal.conflicting_sections:
            current = tuple(
                self._current_conflict(section)
                for section in proposal.conflicting_sections
            )
            return proposal.model_copy(update={"conflicting_sections": current})
        if proposal.disposition == "saved":
            return self.with_organized_markdown(proposal)
        recorded = _recorded_duplicate_path(proposal)
        if recorded is None:
            return proposal
        path = _path_relative_to_memory(recorded, self.memory_root)
        if path is not None and (confirmed := self._confirmed_path(proposal, path)):
            located = proposal.model_copy(
                update={"actual_paths": (str(self.memory_root / confirmed),)}
            )
            return self.with_organized_markdown(located)
        return proposal.model_copy(update={"actual_paths": ()})

    def _current_conflict(self, original: SectionRevision) -> SectionRevision:
        path = self.aliases.get(original.path, original.path)
        digest = self.rewrites.get(
            (path, original.content_digest), original.content_digest
        )
        matches = [
            section
            for section in self.sections.get(path, ())
            if digest_payload(section.content) == digest
        ]
        if len(matches) == 1:
            return SectionRevision.capture(matches[0])
        if not matches and (copy := self._verified_copy(path, original.content_digest)):
            return SectionRevision.capture(copy)
        return original.model_copy(update={"location_unconfirmed": True})

    @cached_property
    def organized_sections(self) -> dict[tuple[str, str], MarkdownSection]:
        """Index verified sections by absolute location and this operation's key."""
        organized = {}
        for op in self.operations:
            fingerprints = op.copied_lessons | op.repaired_lessons
            if not fingerprints:
                continue
            path = self.aliases.get(op.path, op.path)
            location = str(self.memory_root / path)
            sections = {
                digest_payload(section.content): section
                for section in self.sections.get(path, ())
            }
            for key, digest in fingerprints.items():
                if digest in sections:
                    organized[location, key] = sections[digest]
        return organized

    def with_organized_markdown(self, proposal: Proposal) -> Proposal:
        if len(proposal.actual_paths) == 1:
            key = (proposal.actual_paths[0], proposal.proposal_id)
            if section := self.organized_sections.get(key):
                return proposal.model_copy(
                    update={"organized_markdown": section.markdown}
                )
        return proposal

    def verify_outcome(self, outcome: LearningOutcome) -> LearningOutcome:
        """Check reported locations and resolve inherited advice in the same snapshot."""
        matcher = LessonMatcher(
            (), self.resolve_alias or self.root_aliases.get, self.memory_root
        )
        return outcome.model_copy(
            update={"proposals": tuple(self.verify(p) for p in outcome.proposals)}
        ).with_duplicate_locations(matcher)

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

        def matches_assertion(candidate: str) -> bool:
            current = self.sections.get(candidate, ())
            if proposal.equivalent_section_digest and any(
                digest_payload(section.content) == proposal.equivalent_section_digest
                and same_lesson_evidence(path, candidate, section.content)
                for section in current
            ):
                return True
            return bool(
                LessonMatcher(
                    current,
                    self.resolve_alias or self.root_aliases.get,
                    self.memory_root,
                ).find_matching_advice(proposal.source_path, proposal.markdown)
            )

        if (
            matches_assertion(path)
            or (str(self.memory_root / path), proposal.proposal_id)
            in self.organized_sections
        ):
            return path
        if proposal.equivalent_section_digest:
            copied = self._verified_copy(path, proposal.equivalent_section_digest)
            if copied is not None:
                return copied.path
        destination = self.relocations.get(recorded) or self.relocations.get(path)
        if destination is None:
            return None
        destination = self.aliases.get(destination, destination)
        return destination if matches_assertion(destination) else None

    def _verified_copy(
        self, source: str, original_digest: str
    ) -> MarkdownSection | None:
        """Follow a rebased lesson using this move's copy and removal fingerprints."""
        keys = {
            key
            for op in self.operations
            if self.aliases.get(op.path, op.path) == source
            for key, digest in op.removed_lessons.items()
            if digest == original_digest
        }
        for op in self.operations:
            for move_key in keys & op.copied_lessons.keys():
                destination = self.aliases.get(op.path, op.path)
                key = (str(self.memory_root / destination), move_key)
                if section := self.organized_sections.get(key):
                    return section
        return None


def report_paths(outcome: LearningOutcome, memory_root: Path) -> set[str]:
    """Collect paths to recheck for existing duplicates and unresolved conflicts."""
    return {
        section.path for p in outcome.proposals for section in p.conflicting_sections
    } | {path for p in outcome.proposals if (path := duplicate_path(p, memory_root))}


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


def verify_report_locations(
    project: Path,
    outcome: LearningOutcome,
    baseline: SourceSnapshot | None = None,
) -> LearningOutcome:
    """Refresh duplicate and conflict locations against the original checkout.

    If no baseline is supplied, use the checkout and directory found at entry.
    If there are no in-root paths to verify, return the outcome unchanged.
    """
    memory_root = project / MEMORY_ROOT
    paths = report_paths(outcome, memory_root)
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
        path
        for p in outcome.proposals
        if p.disposition == "duplicate"
        and (path := _path_relative_to_memory(p.intended_path, memory_root)) is not None
    }
    sources = publication_sources(
        project, checkout, directory, (*sorted(paths), *sorted(intended - paths))
    )
    return PublicationLocations(
        memory_root,
        sources.sections_at(paths),
        aliases=sources.aliases,
        resolve_alias=sources.resolve_alias,
    ).verify_outcome(outcome)


def publication_sources(
    project: Path,
    checkout: tuple[str, ...],
    directory: tuple[int, int],
    paths: tuple[str, ...],
    current: PublicationView | None = None,
) -> PublicationSources:
    """Get protected evidence from the expected checkout and memory directory.

    Read-only callers can request a fresh capture by omitting the view.
    A locked publisher supplies its final view, including explicit partial
    evidence when the complete corpus could not be captured.
    """
    paths = tuple(dict.fromkeys((*paths, MEMORY_FILE, MEMORY_FILE.lower())))
    if current is None:
        with suppress(OSError, ValueError):
            current = capture_snapshot(project)
    if current is None or current == "partial":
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
        resolve_alias=current.link_target_uri,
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
