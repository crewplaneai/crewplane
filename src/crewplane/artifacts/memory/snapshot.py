"""Protected capture of the editable project memory corpus."""

import hashlib
import os
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from itertools import product
from pathlib import Path

from crewplane.architecture.safe_file_reads import (
    read_contained_bytes,
    stable_file_signature,
)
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
from crewplane.core.workspace.git_reads import run_git

SOURCE_LIMIT = 16 * 1024**2
PARSER_REVISION = "commonmark-sections-v61"


class SourceUnavailable(ValueError):
    """A complete current source could not be established."""


class SourceChanged(SourceUnavailable):
    """The checkout, directory or canonical contents changed during an operation."""


def directory_identity(metadata: os.stat_result) -> tuple[int, int]:
    return metadata.st_dev, metadata.st_ino


@contextmanager
def memory_directory(project_root: Path, create: bool = False) -> Iterator[int]:
    """Anchor every component under the selected project and never follow links."""
    if os.name == "nt":
        raise SourceUnavailable(
            "Markdown memory requires supported POSIX directory and lock operations."
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(project_root, flags)
    try:
        for component in MEMORY_ROOT.split("/"):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(component, mode=0o700, dir_fd=fd)
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class SourceFile:
    path: str
    data: bytes
    sha256: str
    identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class SourceSnapshot:
    project_root: Path
    checkout: tuple[str, ...]
    directory: tuple[int, int]
    files: tuple[SourceFile, ...]
    parser: str = PARSER_REVISION
    configuration: str = "canonical-utf8-16MiB-v1"
    root_path: str = MEMORY_FILE
    root_spellings: tuple[str, ...] = ()

    @cached_property
    def root_file(self) -> SourceFile | None:
        return next((file for file in self.files if file.path == self.root_path), None)

    @cached_property
    def root_aliases(self) -> dict[str, str]:
        return dict.fromkeys(self.root_spellings, self.root_path)

    def observed_alias(self, protected: SourceFile) -> SourceFile | None:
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
        return tuple((item.path, item.sha256) for item in self.files)

    @cached_property
    def snapshot_id(self) -> str:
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
    # An empty ".git" directory in an unrelated ancestor is not a checkout.
    # An invalid marker on the selected project itself must remain diagnosable.
    if not os.path.lexists(project / ".git") and not any(
        marker.is_file()
        or os.path.lexists(marker / "HEAD")
        or os.path.lexists(marker / "objects")
        for parent in project.parents
        for marker in (parent / ".git",)
    ):
        return (str(project),)
    try:
        root = (
            run_git(project, "rev-parse", "--absolute-git-dir").stdout.decode().strip()
        )
        try:
            branch = (
                run_git(project, "symbolic-ref", "-q", "HEAD").stdout.decode().strip()
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
            branch = "detached"
        try:
            commit = (
                run_git(project, "rev-parse", "--verify", "-q", "HEAD")
                .stdout.decode()
                .strip()
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 1 or branch == "detached":
                raise
            commit = "unborn"
        return root, branch, commit
    except (subprocess.SubprocessError, UnicodeError) as error:
        raise SourceUnavailable(
            "Could not establish the current Git checkout identity."
        ) from error


type Inventory = dict[str, tuple[int, int, int, int, int, int]]


def _inventory(fd: int, deadline: float | None) -> Inventory:
    found: Inventory = {}

    def fail(error: OSError) -> None:
        raise error

    entries = os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=fail)
    for base, dirs, files, parent in within_compilation_deadline(entries, deadline):
        dirs[:] = [name for name in dirs if allowed_memory_component(name)]
        for name in within_compilation_deadline(dirs, deadline):
            relative = (Path(base) / name).as_posix()
            if canonical_markdown(relative) and not stat.S_ISDIR(
                os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
            ):
                raise SourceUnavailable(
                    f"Canonical Markdown must be a regular single-link file: {relative}"
                )
        for name in within_compilation_deadline(files, deadline):
            relative = (Path(base) / name).as_posix()
            if canonical_markdown(relative):
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise SourceUnavailable(
                        f"Canonical Markdown must be a regular single-link file: {relative}"
                    )
                found[relative] = stable_file_signature(info)
    return found


def _capture(project: Path, deadline: float | None) -> SourceSnapshot:
    checkout = checkout_identity(project)
    with memory_directory(project) as fd:
        identity = directory_identity(os.fstat(fd))
        inventory = _inventory(fd, deadline)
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
        root_path, root_spellings = _root_spellings(fd, inventory, deadline)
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


def _entry_signature(fd: int, name: str) -> tuple[int, int, int, int, int, int] | None:
    try:
        return stable_file_signature(os.stat(name, dir_fd=fd, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _root_spellings(
    fd: int, inventory: Inventory, deadline: float | None
) -> tuple[str, tuple[str, ...]]:
    if MEMORY_FILE in inventory:
        root_path, signature = MEMORY_FILE, inventory[MEMORY_FILE]
        if _entry_signature(fd, MEMORY_FILE.lower()) != signature:
            return root_path, ()
    else:
        canonical_signature = _entry_signature(fd, MEMORY_FILE)
        if canonical_signature is None:
            return MEMORY_FILE, ()
        signature = canonical_signature
        root_path = next(
            (
                path
                for path, entry in inventory.items()
                if path.casefold() == MEMORY_FILE.casefold() and entry == signature
            ),
            MEMORY_FILE,
        )
        if root_path == MEMORY_FILE:
            return root_path, ()
    return root_path, _verified_root_spellings(fd, root_path, signature, deadline)


def _verified_root_spellings(
    fd: int,
    root_path: str,
    signature: tuple[int, int, int, int, int, int],
    deadline: float | None = None,
) -> tuple[str, ...]:
    # Verify each spelling against the captured entry, including mixed-case links.
    letters = (
        tuple(dict.fromkeys((char.lower(), char.upper()))) for char in MEMORY_FILE
    )
    spellings = (
        "".join(parts)
        for parts in within_compilation_deadline(product(*letters), deadline)
    )
    return tuple(
        name
        for name in spellings
        if name != root_path and _entry_signature(fd, name) == signature
    )


def _observed_entry(
    fd: int, name: str, signature: tuple[int, int, int, int, int, int]
) -> str | None:
    with os.scandir(fd) as entries:
        return next(
            (
                entry.name
                for entry in entries
                if entry.name.casefold() == name.casefold()
                and stable_file_signature(entry.stat(follow_symlinks=False))
                == signature
            ),
            None,
        )


def _observed_path(
    fd: int, path: str, signature: tuple[int, int, int, int, int, int]
) -> str | None:
    """Resolve a protected lookup to the spelling of each observed entry."""
    *directories, name = path.split("/")
    observed = []
    parent = os.dup(fd)
    try:
        for directory in directories:
            child = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            try:
                entry = _observed_entry(
                    parent, directory, stable_file_signature(os.fstat(child))
                )
            finally:
                os.close(parent)
                parent = child
            if entry is None:
                return None
            observed.append(entry)
        leaf = _observed_entry(parent, name, signature)
        return "/".join((*observed, leaf)) if leaf else None
    finally:
        os.close(parent)


def read_source_files(
    project: Path,
    checkout: tuple[str, ...],
    directory: tuple[int, int],
    paths: tuple[str, ...],
    include_root_aliases: bool = False,
) -> dict[str, SourceFile | None]:
    """Return inspected files and confirmed absences from the original checkout."""
    project = project.resolve(strict=True)
    if checkout_identity(project) != checkout:
        raise SourceChanged("The original project memory checkout changed.")
    files: dict[str, SourceFile | None] = {}
    inspected: dict[tuple[str, tuple[int, int, int, int, int, int]], SourceFile] = {}
    remaining = SOURCE_LIMIT
    root_signature = None
    with memory_directory(project) as fd:
        if directory_identity(os.fstat(fd)) != directory:
            raise SourceChanged("The original project memory directory changed.")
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
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                signature = stable_file_signature(info)
                observed = _observed_path(fd, path, signature)
                if observed is None:
                    continue
                entry = (observed, signature)
                file = inspected.get(entry)
                if file is None:
                    data = read_contained_bytes(
                        project, f"{MEMORY_ROOT}/{observed}", remaining
                    )
                if signature != stable_file_signature(
                    os.stat(path, dir_fd=fd, follow_symlinks=False)
                ) or observed != _observed_path(fd, path, signature):
                    continue
            except (OSError, ValueError):
                continue
            if file is None:
                remaining -= len(data)
                file = SourceFile(
                    observed,
                    data,
                    hashlib.sha256(data).hexdigest(),
                    directory_identity(info),
                )
                inspected[entry] = file
            files[path] = file
            if path == MEMORY_FILE:
                root_signature = signature
        if include_root_aliases and root_signature and (root := files.get(MEMORY_FILE)):
            with suppress(OSError):
                if _entry_signature(fd, MEMORY_FILE.lower()) == root_signature:
                    spellings = _verified_root_spellings(fd, root.path, root_signature)
                    if _entry_signature(fd, MEMORY_FILE) == root_signature:
                        files.update(dict.fromkeys(spellings, root))
        with memory_directory(project) as current:
            if (
                directory_identity(os.fstat(current)) != directory
                or checkout_identity(project) != checkout
            ):
                raise SourceChanged(
                    "Project memory changed during report verification."
                )
    return files


def capture_snapshot(
    project_root: Path, deadline: float | None = None
) -> SourceSnapshot:
    project = project_root.resolve(strict=True)
    for attempt in range(3):
        try:
            if deadline is not None:
                remaining_compilation_time(deadline)
            return _capture(project, deadline)
        except TimeoutError:
            raise
        except SourceUnavailable as error:
            if not isinstance(error, SourceChanged) or attempt == 2:
                raise
        except (OSError, UnicodeError, ValueError) as error:
            if attempt == 2:
                raise SourceUnavailable(
                    "Canonical Markdown is absent, unsafe, unreadable, or unstable."
                ) from error
    raise AssertionError("Unreachable capture attempt.")
