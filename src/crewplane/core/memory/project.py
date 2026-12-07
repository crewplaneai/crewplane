"""Canonical project memory paths shared by discovery and Git policy."""

import re
import stat
from pathlib import Path, PurePosixPath

from crewplane.architecture.safe_file_paths import is_safe_relative_path
from crewplane.core.sensitive_names import is_sensitive_name
from crewplane.core.workspace.git_policy import GitTreeMode

MEMORY_ROOT = ".crewplane/memory"
MEMORY_FILE = "MEMORY.md"
MEMORY_TITLE = "Project memory"
INDEX_PATH = ".crewplane/cache/memory-index.sqlite3"
INDEX_REPAIR_PREFIX = ".memory-index-"
INDEX_REPAIR_SUFFIX = ".tmp"
_INDEX_REPAIR = re.compile(
    rf"\.crewplane/cache/{re.escape(INDEX_REPAIR_PREFIX)}[a-z0-9_]{{8}}"
    rf"{re.escape(INDEX_REPAIR_SUFFIX)}(?:-journal)?"
)
_RESERVED = frozenset(
    {
        "backup",
        "backups",
        "cache",
        "reports",
        "execution-results",
        "execution-stages",
        "archive",
        "archives",
        "operations",
        "tmp",
        "temp",
        "drafts",
        "bak",
        "swp",
        "orig",
    }
)


def allowed_memory_component(name: str) -> bool:
    return (
        is_safe_relative_path(name)
        and not name.startswith((".", "~", "#"))
        and not name.endswith(("~", "#"))
        and not _RESERVED.intersection(name.casefold().split("."))
        and not is_sensitive_name(name)
    )


def canonical_markdown(relative: str) -> bool:
    return (
        is_safe_relative_path(relative)
        and PurePosixPath(relative).suffix.casefold() == ".md"
        and PurePosixPath(relative).name.casefold()
        not in {"summary.md", "memory-learning.md"}
        and all(allowed_memory_component(part) for part in relative.split("/"))
    )


def canonical_memory_blob(project_path: str, mode: str) -> bool:
    prefix = MEMORY_ROOT + "/"
    return (
        mode in {GitTreeMode.REGULAR_FILE, GitTreeMode.EXECUTABLE_FILE}
        and project_path.startswith(prefix)
        and canonical_markdown(project_path.removeprefix(prefix))
    )


def generated_memory_index(path: str) -> bool:
    return (
        path
        in (
            INDEX_PATH,
            INDEX_PATH + "-wal",
            INDEX_PATH + "-shm",
            INDEX_PATH + "-journal",
        )
        or _INDEX_REPAIR.fullmatch(path) is not None
    )


def project_memory_enabled(root: Path) -> bool:
    """Presence opts in, including an invalid root so preflight can diagnose it."""
    try:
        if not stat.S_ISDIR((root / ".crewplane").lstat().st_mode):
            return True
        (root / MEMORY_ROOT).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True
