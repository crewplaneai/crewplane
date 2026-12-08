"""Match protected memory lookups to directory entries and root file spellings."""

import os
from itertools import product

from crewplane.architecture.safe_file_reads import stable_file_signature
from crewplane.core.memory.policy import within_compilation_deadline
from crewplane.core.memory.project import MEMORY_FILE

type _FileSignature = tuple[int, int, int, int, int, int]


def entry_signature(fd: int, name: str) -> _FileSignature | None:
    try:
        return stable_file_signature(os.stat(name, dir_fd=fd, follow_symlinks=False))
    except FileNotFoundError:
        return None


def root_spellings(
    fd: int, inventory: dict[str, _FileSignature], deadline: float | None
) -> tuple[str, tuple[str, ...]]:
    if MEMORY_FILE in inventory:
        root_path, signature = MEMORY_FILE, inventory[MEMORY_FILE]
        if entry_signature(fd, MEMORY_FILE.lower()) != signature:
            return root_path, ()
    else:
        canonical_signature = entry_signature(fd, MEMORY_FILE)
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
    return root_path, verified_root_spellings(fd, root_path, signature, deadline)


def verified_root_spellings(
    fd: int,
    root_path: str,
    signature: _FileSignature,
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
        if name != root_path and entry_signature(fd, name) == signature
    )


def _observed_entry(fd: int, name: str, signature: _FileSignature) -> str | None:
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


def observed_path(fd: int, path: str, signature: _FileSignature) -> str | None:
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
