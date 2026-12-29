"""Local permission to change exact Markdown revisions, independent of run history."""

import json
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from pydantic import model_validator

from crewplane.architecture.safe_file_paths import is_single_link_regular_file
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.artifacts.atomic_posix import is_drvfs
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.models import Digest, FrozenModel, Nonempty, digest_payload
from crewplane.core.memory.project import canonical_markdown
from crewplane.core.memory.sections import MarkdownSection

from .publication_journal import WriteJournal
from .snapshot import (
    SourceSnapshot,
    capture_snapshot,
    directory_identity,
    discard_empty_directory,
)

LIMIT = 1024 * 1024
_DIRECTORY = "memory-state"
_FILE = "permissions.json"
_PATH = f".crewplane/{_DIRECTORY}/{_FILE}"
type Directory = tuple[int, int]


class PermissionChanged(ValueError):
    """The observed permission state no longer authorizes publication."""


class PermissionCapacity(ValueError):
    """The complete set of new permissions cannot fit."""


def valid_topic(topic: str | None) -> bool:
    return topic is None or (bool(topic.strip()) and topic.isprintable())


class Permission(FrozenModel):
    path: Nonempty
    revision: Digest
    issuance_id: Digest
    topic: str | None = None
    replaced: Digest | None = None

    @model_validator(mode="after")
    def validate_permission(self) -> Self:
        if not canonical_markdown(self.path):
            raise ValueError("Invalid permission path.")
        if not valid_topic(self.topic):
            raise ValueError("Invalid filing topic.")
        return self

    @classmethod
    def issue(
        cls,
        section: MarkdownSection,
        attempt: str,
        proposal: str,
        topic: str | None,
        replaced: str | None = None,
    ) -> Self:
        revision = revision_digest(section)
        return cls(
            path=section.path,
            revision=revision,
            issuance_id=digest_payload((attempt, proposal, section.path, revision)),
            topic=topic,
            replaced=replaced,
        )


def permission_scope(
    source: SourceSnapshot | WriteJournal,
) -> tuple[tuple[str, ...], Directory]:
    """Grants follow a named branch across commits, or one detached commit."""
    checkout = source.checkout
    if len(checkout) == 3 and checkout[1] != "detached":
        checkout = checkout[:2]
    return checkout, source.directory


class _Record(FrozenModel):
    checkout: tuple[Nonempty, ...]
    directory: Directory
    permissions: tuple[Permission, ...]

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        scope = self.checkout
        if (
            len(scope) not in {1, 2, 3}
            or not Path(scope[0]).is_absolute()
            or any(not part.isprintable() for part in scope)
            or (
                len(scope) == 2
                and not (
                    scope[1].startswith("refs/heads/")
                    and scope[1].removeprefix("refs/heads/")
                )
            )
            or (
                len(scope) == 3
                and (
                    scope[1] != "detached"
                    or len(scope[2]) not in {40, 64}
                    or any(c not in "0123456789abcdef" for c in scope[2])
                )
            )
            or min(self.directory) < 0
        ):
            raise ValueError("Invalid permission scope.")
        entries = self.permissions
        if len({(p.path, p.revision) for p in entries}) != len(entries) or len(
            {p.issuance_id for p in entries}
        ) != len(entries):
            raise ValueError("Duplicate permission.")
        return self


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated permission key.")
    return result


@contextmanager
def _state_directory(project: Path, create: bool) -> Iterator[int | None]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(project / ".crewplane", flags)
    created = False
    try:
        try:
            fd = os.open(_DIRECTORY, flags, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                yield None
                return
            os.mkdir(_DIRECTORY, mode=0o700, dir_fd=parent)
            created = True
            fd = os.open(_DIRECTORY, flags, dir_fd=parent)
        try:
            if create and os.fstat(fd).st_mode & 0o077 and (created or is_drvfs(fd)):
                if created:
                    discard_empty_directory(parent, _DIRECTORY, fd)
                raise PermissionError("Memory permissions require a private directory.")
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


@dataclass(frozen=True)
class _Observed:
    parent: Directory | None
    file: Directory | None = None
    data: bytes | None = None


def _observe(project: Path) -> _Observed:
    with _state_directory(project, False) as fd:
        if fd is None:
            return _Observed(None)
        parent = directory_identity(os.fstat(fd))
        try:
            entry = os.stat(_FILE, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return _Observed(parent)
        if not is_single_link_regular_file(entry):
            raise ValueError("Unsafe permission file.")
        data = read_contained_bytes(project, _PATH, LIMIT)
        if not os.path.samestat(
            entry, os.stat(_FILE, dir_fd=fd, follow_symlinks=False)
        ):
            raise ValueError("Permission file changed during read.")
        return _Observed(parent, directory_identity(entry), data)


@dataclass(frozen=True)
class Permissions:
    """A read-only observation. Writers must reload under the project writer lock."""

    entries: tuple[Permission, ...]
    observed: _Observed

    @classmethod
    def read(cls, snapshot: SourceSnapshot) -> Self:
        return cls.from_observation(snapshot, _observe(snapshot.project_root))

    @classmethod
    def from_observation(cls, snapshot: SourceSnapshot, observed: _Observed) -> Self:
        if observed.data is None:
            return cls((), observed)
        try:
            json.loads(observed.data.decode(), object_pairs_hook=_unique_object)
            record = _Record.model_validate_json(observed.data, strict=True)
        except RecursionError as error:
            raise ValueError("Invalid nested permission data.") from error
        if (record.checkout, record.directory) != permission_scope(snapshot):
            return cls((), observed)
        return cls(record.permissions, observed)

    def matching(self, snapshot: SourceSnapshot) -> dict[str, Permission]:
        """Match unique exact revisions. Equivalent-copy checks remain independent."""
        by_revision = {(p.path, p.revision): p for p in self.entries}
        unique: dict[Permission, str | None] = {}
        for section in snapshot.lesson_matcher.sections:
            entry = by_revision.get((section.path, revision_digest(section)))
            if entry is not None:
                unique[entry] = section.identity if entry not in unique else None
        return {key: entry for entry, key in unique.items() if key is not None}

    def lost_issuance_ids(self, matching: dict[str, Permission]) -> frozenset[str]:
        live = set(matching.values())
        return frozenset(p.issuance_id for p in self.entries if p not in live)

    def unchanged_since(self, previous: Self) -> bool:
        """An unsuccessful first write can create just the private directory."""
        return self == previous or (
            previous.observed.parent is None and self.observed.file is None
        )

    def check_current(self, snapshot: SourceSnapshot) -> None:
        try:
            current = _observe(snapshot.project_root)
        except (OSError, ValueError) as error:
            raise PermissionChanged("Cannot verify current permissions.") from error
        if current != self.observed:
            raise PermissionChanged("Permissions changed before publication.")

    def persist(
        self,
        snapshot: SourceSnapshot,
        entries: Iterable[Permission],
        check: Callable[[], None],
    ) -> Self:
        """Replace precisely the observed state, even when switching checkout scope."""
        current = tuple(entries)
        if current == self.entries:
            return self
        checkout, directory = permission_scope(snapshot)
        record = _Record(checkout=checkout, directory=directory, permissions=current)
        data = record.model_dump_json(exclude_none=True).encode()
        if len(data) > LIMIT:
            raise PermissionCapacity("Permissions exceed 1 MiB.")
        project = snapshot.project_root
        with _state_directory(project, True) as fd:
            assert fd is not None
            parent = directory_identity(os.fstat(fd))
            expected = self.observed
            if expected.parent is None:
                expected = _Observed(parent)

            def guard() -> None:
                check()
                if parent != expected.parent or _observe(project) != expected:
                    raise ValueError("Permission state changed before publication.")

            guarded_write_bytes(fd, _FILE, data, expected.file is not None, guard)
            observed = _observe(project)
            if observed.parent != parent or observed.data != data:
                raise ValueError("Permission state could not be confirmed.")
            return type(self)(current, observed)


@dataclass(frozen=True)
class PermissionObservation:
    """A complete corpus paired with the permissions that preceded it."""

    snapshot: SourceSnapshot
    matching: dict[str, Permission] | None = None
    lost_issuance_ids: frozenset[str] = frozenset()

    @classmethod
    def capture(cls, project: Path) -> Self:
        # Reading the grants first prevents an older corpus from retiring a
        # permission issued by a writer between the two reads.
        try:
            observed = _observe(project)
        except (OSError, ValueError):
            return cls(capture_snapshot(project))
        snapshot = capture_snapshot(project)
        try:
            state = Permissions.from_observation(snapshot, observed)
            matching = state.matching(snapshot)
        except (OSError, ValueError):
            return cls(snapshot)
        return cls(snapshot, matching, state.lost_issuance_ids(matching))
