"""Protected capture of the editable project memory corpus."""

import errno
import hashlib
import os
import stat
import subprocess
import unicodedata
from codecs import BOM_UTF8
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import cast
from urllib.parse import quote

from crewplane.architecture.safe_file_operations import safe_file_operations
from crewplane.architecture.safe_file_paths import is_safe_path_component
from crewplane.architecture.safe_file_reads import (
    FileSignature,
    read_contained_bytes,
    stable_file_signature,
)
from crewplane.core.memory.lesson_matcher import LessonMatcher
from crewplane.core.memory.markdown_uri import linked_path, memory_relative_uri
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.policy import (
    remaining_compilation_time,
    within_compilation_deadline,
)
from crewplane.core.memory.project import (
    MEMORY_FILE,
    MEMORY_ROOT,
    allowed_memory_component,
    canonical_markdown,
)
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)
from crewplane.core.workspace.git_reads import run_git

from . import snapshot_spellings

SOURCE_LIMIT = 16 * 1024**2
PARSER_REVISION = "commonmark-bullets-v4"
_CAPTURE_ATTEMPTS = 3


class SourceUnavailable(ValueError):
    """A complete current source could not be established."""


class SourceChanged(SourceUnavailable):
    """The checkout, directory or canonical contents changed during an operation."""


def directory_identity(metadata: os.stat_result) -> tuple[int, int]:
    """Return the device and inode of the filesystem object in a stat result."""
    return metadata.st_dev, metadata.st_ino


@contextmanager
def memory_directory(project_root: Path, create: bool = False) -> Iterator[int]:
    """Yield a scoped directory descriptor without following links.

    With create enabled, create missing components under the selected project.
    The caller borrows the descriptor until the context exits.
    """
    if os.name == "nt":
        raise SourceUnavailable(
            "Markdown memory requires supported POSIX directory and lock operations."
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(project_root, flags)
        stack.callback(os.close, fd)
        for component in MEMORY_ROOT.split("/"):
            parent = fd
            created = create and _create_memory_component(parent, component)
            fd = os.open(component, flags, dir_fd=parent)
            stack.callback(os.close, fd)
        try:
            yield fd
        except BaseException:
            if created:
                discard_empty_directory(parent, component, fd)
            raise


def _create_memory_component(fd: int, component: str) -> bool:
    try:
        os.mkdir(component, mode=0o700, dir_fd=fd)
    except FileExistsError:
        return False
    return True


def discard_empty_directory(parent: int, name: str, fd: int) -> None:
    """Roll back only our own empty directory, keeping concurrent additions."""
    try:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if os.path.samestat(current, os.fstat(fd)):
            os.rmdir(name, dir_fd=parent)
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
            raise


def markdown_encoding(data: bytes) -> str:
    """Preserve the file's UTF-8 signature when editing its Markdown."""
    return "utf-8-sig" if data.startswith(BOM_UTF8) else "utf-8"


def _link_target_key(path: str) -> str:
    """Group possible filesystem aliases without changing the path used for lookup."""
    return unicodedata.normalize("NFD", path).casefold()


def link_identity(project: Path, path: str) -> tuple[int, int]:
    with safe_file_operations().open_contained_file(
        project, f"{MEMORY_ROOT}/{path}"
    ) as descriptor:
        return directory_identity(os.fstat(descriptor))


@dataclass(frozen=True)
class SourceFile:
    """Observed relative path, captured bytes, SHA-256 and optional device/inode."""

    path: str
    data: bytes
    sha256: str
    identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class SourceSnapshot:
    """Frozen checkout and directory identities, source bytes and parser settings.

    Files use their observed spellings in sorted path order in a complete capture.
    Root spellings are separate observations, not extra source files.
    """

    project_root: Path
    checkout: tuple[str, ...]
    directory: tuple[int, int]
    files: tuple[SourceFile, ...]
    parser: str = PARSER_REVISION
    configuration: str = "canonical-utf8-16MiB-v1"
    root_path: str = MEMORY_FILE
    root_spellings: tuple[str, ...] = ()

    @cached_property
    def sections_by_path(self) -> dict[str, tuple[MarkdownSection, ...]]:
        """Parse the frozen corpus once under a single section budget."""
        budget = SectionBudget()
        return {
            file.path: section_markdown(file.path, file.data, budget)
            for file in self.files
        }

    @cached_property
    def lesson_matcher(self) -> LessonMatcher:
        sections = tuple(s for items in self.sections_by_path.values() for s in items)
        return self.matcher_for(sections)

    def matcher_for(self, sections: tuple[MarkdownSection, ...]) -> LessonMatcher:
        """Resolve links against this capture, including for indexed sections."""
        return LessonMatcher(
            sections, self.link_target_uri, self.project_root / MEMORY_ROOT
        )

    @cached_property
    def root_file(self) -> SourceFile | None:
        """Return the captured file at the observed root path, if present."""
        return next((file for file in self.files if file.path == self.root_path), None)

    @cached_property
    def root_aliases(self) -> dict[str, str]:
        """Map verified root spelling variants to the captured root path."""
        return dict.fromkeys(self.root_spellings, self.root_path)

    @cached_property
    def _link_targets(self) -> dict[str, dict[tuple[int, int], str]]:
        targets: dict[str, dict[tuple[int, int], str]] = {}
        for file in self.files:
            if file.identity is not None:
                key = _link_target_key(file.path)
                targets.setdefault(key, {})[file.identity] = file.path
        return targets

    def link_target(self, name: str) -> str | None:
        """Only a verified file identity can join different topic spellings."""
        if name in self.root_aliases:
            return self.root_aliases[name]
        candidates = self._link_targets.get(_link_target_key(name))
        if not candidates:
            return None
        if name in candidates.values():
            return name
        try:
            return candidates.get(link_identity(self.project_root, name))
        except FileNotFoundError:
            return None

    def _is_directory_alias(self, prefix: tuple[str, ...]) -> bool:
        project = self.project_root
        checkout = project.as_posix().split("/")
        expected = (*checkout, *MEMORY_ROOT.split("/"))
        if len(prefix) != len(expected) or prefix[0] != expected[0]:
            return False
        if any(
            not is_safe_path_component(part)
            or _link_target_key(part) != _link_target_key(original)
            for part, original in zip(prefix[1:], expected[1:], strict=True)
            if part != original
        ):
            return False
        lookup = safe_file_operations().contained_directory
        current = project
        for name in reversed(prefix[1 : len(checkout)]):
            if name != current.name:
                alias = lookup(current.parent, (name,))
                if alias is None or not os.path.samestat(
                    alias.lstat(), current.lstat()
                ):
                    return False
            current = current.parent
        directory = lookup(project, prefix[len(checkout) :])
        return (
            directory is not None
            and directory_identity(directory.lstat()) == self.directory
        )

    def link_path(self, uri: str) -> str | None:
        relative = memory_relative_uri(
            self.project_root / MEMORY_ROOT, uri, self._is_directory_alias
        )
        return linked_path(relative)

    def link_target_uri(self, uri: str) -> str | None:
        try:
            name = self.link_path(uri)
        except UnicodeDecodeError:
            return None
        if name is not None and (target := self.link_target(name)):
            return quote(target, safe="/")
        return None

    def observed_alias(self, protected: SourceFile) -> SourceFile | None:
        """Find the first captured case variant with matching identity and digest."""
        return next(
            (
                file
                for file in self.files
                if file.path.casefold() == protected.path.casefold()
                and (file.identity, file.sha256)
                == (protected.identity, protected.sha256)
            ),
            None,
        )

    @cached_property
    def manifest(self) -> tuple[tuple[str, str], ...]:
        """List captured paths and digests in file order, without alias entries."""
        return tuple((item.path, item.sha256) for item in self.files)

    @cached_property
    def snapshot_id(self) -> str:
        """Digest the captured identities, parser settings and ordered manifest."""
        return digest_payload(
            (
                str(self.project_root),
                self.checkout,
                self.directory,
                self.parser,
                self.configuration,
                self.manifest,
            )
        )


def checkout_identity(project: Path) -> tuple[str, ...]:
    """Return the project path alone or a three-part Git identity.

    Git identity is the absolute Git directory, symbolic HEAD (or "detached"),
    and HEAD commit (or "unborn" for a branch without a commit).
    Unexpected Git exit statuses, subprocess timeouts, or undecodable output
    raise SourceUnavailable. Process launch errors propagate.
    """
    if not _has_git_marker(project):
        return (str(project),)
    try:
        root = _git_text(project, "rev-parse", "--absolute-git-dir")
        branch = _checkout_branch(project)
        commit = _checkout_commit(project, branch)
        return root, branch, commit
    except (subprocess.SubprocessError, UnicodeError) as error:
        raise SourceUnavailable(
            "Could not establish the current Git checkout identity."
        ) from error


def _has_git_marker(project: Path) -> bool:
    # Diagnose any local marker, but ignore an empty .git directory in an ancestor.
    return os.path.lexists(project / ".git") or any(
        _is_ancestor_git_marker(parent / ".git") for parent in project.parents
    )


def _is_ancestor_git_marker(marker: Path) -> bool:
    return (
        marker.is_file()
        or os.path.lexists(marker / "HEAD")
        or os.path.lexists(marker / "objects")
    )


def _git_text(project: Path, *args: str) -> str:
    return run_git(project, *args).stdout.decode().strip()


def _checkout_branch(project: Path) -> str:
    try:
        return _git_text(project, "symbolic-ref", "-q", "HEAD")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return "detached"


def _checkout_commit(project: Path, branch: str) -> str:
    try:
        return _git_text(project, "rev-parse", "--verify", "-q", "HEAD")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1 or branch == "detached":
            raise
        return "unborn"


type Inventory = dict[str, FileSignature]
type _ObservedEntry = tuple[str, FileSignature]


def _inventory(fd: int, deadline: float | None) -> Inventory:
    found: Inventory = {}

    def fail(error: OSError) -> None:
        raise error

    # os.fwalk is documented as a generator, but its stub exposes only Iterator.
    entries = cast(
        Generator[tuple[str, list[str], list[str], int]],
        os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=fail),
    )
    with closing(entries) as walk:
        for base, dirs, files, parent in within_compilation_deadline(walk, deadline):
            dirs[:] = [name for name in dirs if allowed_memory_component(name)]
            for name in within_compilation_deadline(dirs, deadline):
                _check_directory_entry(parent, base, name)
            for name in within_compilation_deadline(files, deadline):
                _record_file_entry(found, parent, base, name)
    return found


def _check_directory_entry(parent: int, base: str, name: str) -> None:
    relative = (Path(base) / name).as_posix()
    if canonical_markdown(relative) and not stat.S_ISDIR(
        os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    ):
        raise _invalid_markdown_entry(relative)


def _record_file_entry(found: Inventory, parent: int, base: str, name: str) -> None:
    relative = (Path(base) / name).as_posix()
    if not canonical_markdown(relative):
        return
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not _is_single_link_file(info):
        raise _invalid_markdown_entry(relative)
    found[relative] = stable_file_signature(info)


def _invalid_markdown_entry(relative: str) -> SourceUnavailable:
    return SourceUnavailable(
        f"Canonical Markdown must be a regular single-link file: {relative}"
    )


def _is_single_link_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _capture(project: Path, deadline: float | None) -> SourceSnapshot:
    checkout = checkout_identity(project)
    with memory_directory(project) as fd:
        identity = directory_identity(os.fstat(fd))
        inventory = _inventory(fd, deadline)
        files = _collect_canonical_files(project, inventory, deadline)
        root_path, root_spellings = snapshot_spellings.root_spellings(
            fd, inventory, deadline
        )
        with memory_directory(project) as current:
            if (
                identity != directory_identity(os.fstat(current))
                or inventory != _inventory(current, deadline)
                or checkout != checkout_identity(project)
            ):
                raise SourceChanged("Project memory changed during capture.")
    if deadline is not None:
        remaining_compilation_time(deadline)
    return SourceSnapshot(
        project,
        checkout,
        identity,
        tuple(files),
        root_path=root_path,
        root_spellings=root_spellings,
    )


def _collect_canonical_files(
    project: Path, inventory: Inventory, deadline: float | None
) -> list[SourceFile]:
    if sum(signature[2] for signature in inventory.values()) > SOURCE_LIMIT:
        raise SourceUnavailable(
            "Canonical Markdown exceeds the 16 MiB aggregate source limit."
        )
    files = []
    remaining = SOURCE_LIMIT
    for path in within_compilation_deadline(sorted(inventory), deadline):
        data = read_contained_bytes(
            project, f"{MEMORY_ROOT}/{path}", remaining, deadline
        )
        remaining -= len(data)
        data.decode("utf-8")
        files.append(
            SourceFile(
                path, data, hashlib.sha256(data).hexdigest(), inventory[path][:2]
            )
        )
    return files


def read_source_files(
    project: Path,
    checkout: tuple[str, ...],
    directory: tuple[int, int],
    paths: tuple[str, ...],
    include_root_aliases: bool = False,
) -> dict[str, SourceFile | None]:
    """Inspect requested paths without requiring a complete snapshot.

    Return verified files keyed by requested path and confirmed absences as
    None. Omit filtered or unverifiable paths; those are not evidence of
    absence. File paths store the observed spelling. With include_root_aliases,
    add verified aliases of the requested root after inspecting the batch.
    Raise SourceChanged if the original checkout or directory no longer matches.
    """
    project = project.resolve(strict=True)
    if checkout_identity(project) != checkout:
        raise SourceChanged("The original project memory checkout changed.")
    with memory_directory(project) as fd:
        if directory_identity(os.fstat(fd)) != directory:
            raise SourceChanged("The original project memory directory changed.")
        files, root_signature = _inspect_requested_paths(project, fd, paths)
        if include_root_aliases and root_signature and (root := files.get(MEMORY_FILE)):
            files.update(
                dict.fromkeys(_inspect_root_aliases(fd, root, root_signature), root)
            )
        with memory_directory(project) as current:
            if (
                directory_identity(os.fstat(current)) != directory
                or checkout_identity(project) != checkout
            ):
                raise SourceChanged(
                    "Project memory changed during report verification."
                )
    return files


def _inspect_requested_paths(
    project: Path, fd: int, paths: tuple[str, ...]
) -> tuple[dict[str, SourceFile | None], FileSignature | None]:
    files: dict[str, SourceFile | None] = {}
    inspected: dict[_ObservedEntry, SourceFile] = {}
    remaining = SOURCE_LIMIT
    root_signature = None
    for path in paths:
        if not canonical_markdown(path):
            continue
        try:
            info = os.stat(path, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            files[path] = None
            continue
        except OSError:
            continue
        try:
            confirmed = _read_confirmed_entry(
                project, fd, path, info, inspected, remaining
            )
        except (OSError, ValueError):
            continue
        if confirmed is None:
            continue
        entry, file = confirmed
        observed, signature = entry
        if isinstance(file, bytes):
            remaining -= len(file)
            file = SourceFile(
                observed,
                file,
                hashlib.sha256(file).hexdigest(),
                directory_identity(info),
            )
            inspected[entry] = file
        files[path] = file
        if path == MEMORY_FILE:
            root_signature = signature
    return files, root_signature


def _read_confirmed_entry(
    project: Path,
    fd: int,
    path: str,
    info: os.stat_result,
    inspected: dict[_ObservedEntry, SourceFile],
    remaining: int,
) -> tuple[_ObservedEntry, SourceFile | bytes] | None:
    if not _is_single_link_file(info):
        return None
    signature = stable_file_signature(info)
    observed = snapshot_spellings.observed_path(fd, path, signature)
    if observed is None:
        return None
    entry = (observed, signature)
    cached = inspected.get(entry)
    content = (
        cached
        if cached is not None
        else read_contained_bytes(project, f"{MEMORY_ROOT}/{observed}", remaining)
    )
    if signature != stable_file_signature(
        os.stat(path, dir_fd=fd, follow_symlinks=False)
    ) or observed != snapshot_spellings.observed_path(fd, path, signature):
        return None
    return entry, content


def _inspect_root_aliases(
    fd: int, root: SourceFile, signature: FileSignature
) -> tuple[str, ...]:
    with suppress(OSError):
        if snapshot_spellings.entry_signature(fd, MEMORY_FILE.lower()) == signature:
            spellings = snapshot_spellings.verified_root_spellings(
                fd, root.path, signature
            )
            if snapshot_spellings.entry_signature(fd, MEMORY_FILE) == signature:
                return spellings
    return ()


def capture_snapshot(
    project_root: Path, deadline: float | None = None
) -> SourceSnapshot:
    """Capture a complete, stable snapshot of eligible UTF-8 Markdown.

    Deadline is an absolute monotonic time, or None for no compilation deadline.
    Deadline expiry propagates as TimeoutError without a retry. Drift detected
    by final checkout, directory, or inventory revalidation on the last attempt
    raises SourceChanged. An unavailable corpus or exhausted read or decode
    failures, including edits rejected by protected reads, raise SourceUnavailable.
    Errors resolving the selected project path propagate before capture starts.
    """
    project = project_root.resolve(strict=True)
    for attempt in range(1, _CAPTURE_ATTEMPTS + 1):
        last_attempt = attempt == _CAPTURE_ATTEMPTS
        try:
            if deadline is not None:
                remaining_compilation_time(deadline)
            return _capture(project, deadline)
        except TimeoutError:
            raise
        except SourceChanged:
            if last_attempt:
                raise
        except SourceUnavailable:
            raise
        except (OSError, UnicodeError, ValueError) as error:
            if last_attempt:
                raise SourceUnavailable(
                    "Canonical Markdown is absent, unsafe, unreadable, or unstable."
                ) from error
    raise AssertionError("Unreachable capture attempt.")
