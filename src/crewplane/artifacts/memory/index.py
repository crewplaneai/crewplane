"""Disposable SQLite generations. Every search result is bound to captured Markdown."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter, ValidationError

from crewplane.architecture.safe_file_reads import open_regular_file
from crewplane.architecture.safe_files import (
    contained_directory,
    ensure_contained_directory,
    ensure_single_link_regular_file,
)
from crewplane.core.memory.lexical import LexicalCorpus, section_fields
from crewplane.core.memory.markdown import SectionBudgetExceeded
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.policy import within_compilation_deadline
from crewplane.core.memory.project import (
    INDEX_PATH,
    INDEX_REPAIR_PREFIX,
    INDEX_REPAIR_SUFFIX,
)
from crewplane.core.memory.query import MemoryQuery, tokens
from crewplane.core.memory.scoring import SectionVector
from crewplane.core.memory.sections import (
    MarkdownSection,
    PreparedMemory,
    SectionBudget,
    section_markdown,
)

from .snapshot import SourceSnapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .snapshot import SourceFile

try:
    import sqlite3
except ImportError:
    SQLITE_AVAILABLE = False
else:
    SQLITE_AVAILABLE = True


_SECTIONS = TypeAdapter(tuple[MarkdownSection, ...])
_SCHEMA = 1


class _CachedFile(NamedTuple):
    digest: object
    encoded_sections: object
    checksum: object


class _GenerationStatus(NamedTuple):
    config: str
    matches_snapshot: bool
    reusable_file_rows: bool


def _sqlite_sidecars(path: Path) -> Iterator[Path]:
    for suffix in ("-wal", "-shm", "-journal"):
        yield path.with_name(path.name + suffix)


def cache_path(root: Path, writable: bool) -> Path:
    """Validate the index location, creating its parent only in writable mode."""
    path = root / INDEX_PATH
    parent = Path(INDEX_PATH).parent.as_posix()
    directory = (
        ensure_contained_directory(root, parent)
        if writable
        else contained_directory(root, parent)
    )
    if directory is None:
        raise ValueError("Memory index directory is unsafe.")
    for candidate in (path, *_sqlite_sidecars(path)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Memory index is not a regular single-link file.")
    return path


@contextmanager
def _database(path: Path, writable: bool) -> Iterator[sqlite3.Connection]:
    if writable:
        ensure_single_link_regular_file(path)
    with open_regular_file(path) as fd:
        if writable and os.fstat(fd).st_mode & 0o077:
            raise sqlite3.DatabaseError("Memory cache must be private before writing.")
        header = os.read(fd, 20)
    # A foreign WAL database can create -shm even for a read-only connection.
    if (header or not writable) and (
        header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01"
    ):
        raise sqlite3.DatabaseError("Unsupported memory cache header or journal mode.")
    uri = path.as_uri() + ("?mode=rw" if writable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
        yield db


def _initialize(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS generation (id TEXT, config TEXT, schema INTEGER, keywords_sha256 TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, digest TEXT, sections BLOB, checksum TEXT)"
    )
    db.execute(
        r"""CREATE VIRTUAL TABLE IF NOT EXISTS keywords USING fts5(
            id UNINDEXED, heading, body, evidence,
            tokenize = "unicode61 tokenchars '._/:-\'"
        )"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS inputs (input TEXT PRIMARY KEY)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS vectors (input TEXT, model TEXT, vector BLOB, PRIMARY KEY(input, model))"
    )


def prepare_memory(
    snapshot: SourceSnapshot, writable: bool, deadline: float | None = None
) -> PreparedMemory:
    """Prepare captured Markdown with SQLite when its generation is usable.

    Writable calls can refresh or repair the cache. Read-only calls never
    rebuild it. An unusable cache falls back to in-memory Markdown; time and
    section budget exhaustion still propagate.
    """
    if not SQLITE_AVAILABLE:
        return _in_memory(
            snapshot, "SQLite unavailable. Using current Markdown in memory.", deadline
        )
    try:
        path = cache_path(snapshot.project_root, writable)
        return _prepare_or_repair(snapshot, path, writable, deadline)
    except (TimeoutError, SectionBudgetExceeded):
        raise
    except (OSError, sqlite3.Error, ValueError, ValidationError):
        return _in_memory(
            snapshot,
            "The derived index is unavailable. Using current Markdown in memory.",
            deadline,
        )


def _prepare_or_repair(
    snapshot: SourceSnapshot, path: Path, writable: bool, deadline: float | None
) -> PreparedMemory:
    try:
        before = path.lstat()
    except FileNotFoundError:
        before = None
    try:
        return _prepare(snapshot, path, writable, deadline)
    except (sqlite3.DatabaseError, ValidationError) as error:
        if (
            not writable
            or before is None
            or getattr(error, "sqlite_errorcode", None)
            in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
        ):
            raise
        return _repair_index(snapshot, path, before, deadline)


def _repair_index(
    snapshot: SourceSnapshot, path: Path, before: os.stat_result, deadline: float | None
) -> PreparedMemory:
    # Build the replacement privately. A contending generation remains usable.
    fd, name = tempfile.mkstemp(
        dir=path.parent, prefix=INDEX_REPAIR_PREFIX, suffix=INDEX_REPAIR_SUFFIX
    )
    os.close(fd)
    rebuilt = Path(name)
    try:
        result = _prepare(snapshot, rebuilt, True, deadline)
        if not os.path.samestat(before, path.lstat()) or any(
            sidecar.exists() for sidecar in _sqlite_sidecars(path)
        ):
            return _in_memory(snapshot, "The index changed during repair.", deadline)
        os.replace(rebuilt, path)
        return result
    finally:
        rebuilt.unlink(missing_ok=True)


def _keyword_digest(db: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    for row in db.execute(
        "SELECT id, heading, body, evidence FROM keywords ORDER BY rowid"
    ):
        if any(not isinstance(value, str) for value in row):
            raise sqlite3.DatabaseError("Invalid cached keyword fields.")
        digest.update(bytes.fromhex(digest_payload(row)))
    return digest.hexdigest()


def _prepare(
    snapshot: SourceSnapshot, path: Path, writable: bool, deadline: float | None
) -> PreparedMemory:
    with _database(path, writable) as db:
        if writable:
            db.execute("BEGIN IMMEDIATE")
            _initialize(db)
        else:
            db.execute("BEGIN")
        generation = _validate_generation(db, snapshot, writable)
        if not writable and not generation.matches_snapshot:
            return _in_memory(snapshot, "The derived index is stale.", deadline)
        cached_files = _cached_file_rows(db) if generation.reusable_file_rows else {}
        if generation.matches_snapshot and {
            key: row.digest for key, row in cached_files.items()
        } != dict(snapshot.manifest):
            raise sqlite3.DatabaseError(
                "Memory file rows disagree with the current snapshot."
            )
        refresh = writable and not generation.matches_snapshot
        sections = _prepare_sections(db, snapshot, cached_files, refresh, deadline)
        if refresh:
            _publish_generation(db, snapshot, generation.config, sections, deadline)
        return PreparedMemory(
            snapshot.snapshot_id,
            tuple(sections),
            "fts5",
            root_path=snapshot.root_path,
            matcher_for=snapshot.matcher_for,
        )


def _validate_generation(
    db: sqlite3.Connection, snapshot: SourceSnapshot, writable: bool
) -> _GenerationStatus:
    row = db.execute(
        "SELECT id, config, schema, keywords_sha256 FROM generation"
    ).fetchone()
    generation_id, cached_config, schema, keywords_sha256 = (
        row if row is not None else (None, None, None, None)
    )
    if writable and row is not None and schema != _SCHEMA:
        raise sqlite3.DatabaseError("The memory index schema requires a rebuild.")
    config = digest_payload(
        (
            str(snapshot.project_root),
            snapshot.directory,
            snapshot.parser,
            snapshot.configuration,
        )
    )
    matches_id = row is not None and generation_id == snapshot.snapshot_id
    reusable = (cached_config, schema) == (config, _SCHEMA)
    matches_snapshot = matches_id and reusable
    if matches_snapshot and keywords_sha256 != _keyword_digest(db):
        raise sqlite3.DatabaseError(
            "Memory keyword contents disagree with the committed generation."
        )
    return _GenerationStatus(
        config,
        matches_snapshot=matches_snapshot,
        reusable_file_rows=reusable,
    )


def _cached_file_rows(db: sqlite3.Connection) -> dict[str, _CachedFile]:
    return {
        path: _CachedFile(digest, encoded_sections, checksum)
        for path, digest, encoded_sections, checksum in db.execute(
            "SELECT path,digest,sections,checksum FROM files"
        )
    }


def _prepare_sections(
    db: sqlite3.Connection,
    snapshot: SourceSnapshot,
    cached_files: dict[str, _CachedFile],
    refresh: bool,
    deadline: float | None,
) -> list[MarkdownSection]:
    sections: list[MarkdownSection] = []
    budget = SectionBudget()
    if refresh:
        db.execute("DELETE FROM files")
        db.execute("DELETE FROM keywords")
    for source in within_compilation_deadline(snapshot.files, deadline):
        parsed = _read_source_sections(source, cached_files.get(source.path), budget)
        sections.extend(parsed)
        if refresh:
            _store_file_sections(db, source, parsed)
    return sections


def _read_source_sections(
    source: SourceFile, cached: _CachedFile | None, budget: SectionBudget
) -> tuple[MarkdownSection, ...]:
    if cached is None or cached.digest != source.sha256:
        return section_markdown(source.path, source.data, budget)
    encoded = cached.encoded_sections
    if (
        not isinstance(encoded, bytes)
        or cached.checksum != hashlib.sha256(encoded).hexdigest()
    ):
        raise sqlite3.DatabaseError("Invalid cached Markdown checksum.")
    parsed = _SECTIONS.validate_json(encoded)
    for section in parsed:
        budget.charge_section(section)
    if any(s.path != source.path or s.source_hash != source.sha256 for s in parsed):
        raise sqlite3.DatabaseError("Cached section belongs to different Markdown.")
    return parsed


def _store_file_sections(
    db: sqlite3.Connection, source: SourceFile, parsed: tuple[MarkdownSection, ...]
) -> None:
    encoded = _SECTIONS.dump_json(parsed)
    db.execute(
        "INSERT INTO files VALUES(?,?,?,?)",
        (source.path, source.sha256, encoded, hashlib.sha256(encoded).hexdigest()),
    )


def _publish_generation(
    db: sqlite3.Connection,
    snapshot: SourceSnapshot,
    config: str,
    sections: list[MarkdownSection],
    deadline: float | None,
) -> None:
    db.executemany(
        "INSERT INTO keywords VALUES(?,?,?,?)",
        (_keywords(s) for s in within_compilation_deadline(sections, deadline)),
    )
    db.execute("DELETE FROM inputs")
    db.executemany(
        "INSERT OR IGNORE INTO inputs VALUES(?)",
        (
            (digest_payload(s.encoder_text),)
            for s in within_compilation_deadline(sections, deadline)
        ),
    )
    db.execute("DELETE FROM vectors WHERE input NOT IN (SELECT input FROM inputs)")
    db.execute("DELETE FROM generation")
    db.execute(
        "INSERT INTO generation VALUES(?,?,?,?)",
        (snapshot.snapshot_id, config, _SCHEMA, _keyword_digest(db)),
    )


def _matches_snapshot(db: sqlite3.Connection, snapshot_id: str) -> bool:
    row: tuple[object, ...] | None = db.execute("SELECT id FROM generation").fetchone()
    return row == (snapshot_id,)


def reusable_vectors(
    project: Path, snapshot_id: str, model: str
) -> dict[str, SectionVector]:
    """Read vectors for this model and snapshot, or return an empty cache miss."""
    if not SQLITE_AVAILABLE:
        return {}
    try:
        with _database(cache_path(project, False), False) as db:
            db.execute("BEGIN")
            if not _matches_snapshot(db, snapshot_id):
                return {}
            return {
                key: SectionVector(input_id=key, model=model, data=value)
                for key, value in db.execute(
                    "SELECT input, vector FROM vectors WHERE model=? LIMIT 8192",
                    (model,),
                )
            }
    except (ValueError, OSError, sqlite3.Error):
        return {}


def store_vectors(
    project: Path, snapshot_id: str, vectors: tuple[SectionVector, ...]
) -> bool:
    """Store vectors for inputs in the matching generation.

    False means the write was deferred because the cache was unavailable or
    its generation changed. True does not imply every input was present.
    """
    if not SQLITE_AVAILABLE:
        return False
    try:
        with _database(cache_path(project, True), True) as db:
            db.execute("BEGIN IMMEDIATE")
            if not _matches_snapshot(db, snapshot_id):
                return False
            db.executemany(
                "INSERT OR REPLACE INTO vectors SELECT ?,?,? WHERE EXISTS (SELECT 1 FROM inputs WHERE input=?)",
                ((v.input_id, v.model, v.data, v.input_id) for v in vectors),
            )
            return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _keywords(section: MarkdownSection) -> tuple[str, ...]:
    return (
        section.identity,
        *(" ".join(tokens(text)[0]) for text in section_fields(section)),
    )


def _in_memory(
    snapshot: SourceSnapshot, reason: str, deadline: float | None
) -> PreparedMemory:
    budget = SectionBudget()
    sections = tuple(
        section
        for source in within_compilation_deadline(snapshot.files, deadline)
        for section in section_markdown(source.path, source.data, budget)
    )
    return PreparedMemory(
        snapshot.snapshot_id,
        sections,
        diagnostic=reason,
        root_path=snapshot.root_path,
        matcher_for=snapshot.matcher_for,
    )


def keyword_rankings(
    project: Path,
    view: PreparedMemory,
    queries: dict[str, MemoryQuery],
    deadline: float | None = None,
) -> tuple[PreparedMemory, dict[str, tuple[str, ...]]]:
    """Rank queries against the prepared snapshot and return its effective view.

    If the SQLite generation disappeared, changed, or cannot be read, use the
    same frozen Markdown sections with the in-memory engine instead.
    """
    if view.engine == "fts5":
        ranks = _rank_current_generation(project, view, queries, deadline)
        if ranks is not None:
            return view, ranks
        view = replace(
            view,
            engine="memory",
            diagnostic="Prepared SQLite generation changed. Using frozen Markdown.",
        )
    corpus = LexicalCorpus(view.sections)
    return view, {
        key: corpus.rank(query)
        for key, query in within_compilation_deadline(queries.items(), deadline)
    }


def _rank_current_generation(
    project: Path,
    view: PreparedMemory,
    queries: dict[str, MemoryQuery],
    deadline: float | None,
) -> dict[str, tuple[str, ...]] | None:
    try:
        with _database(cache_path(project, False), False) as db:
            db.execute("BEGIN")
            if not _matches_snapshot(db, view.snapshot_id):
                return None
            return {
                key: _rank_view_keywords(db, view, query)
                for key, query in within_compilation_deadline(queries.items(), deadline)
            }
    except TimeoutError:
        raise
    except (OSError, sqlite3.Error, ValueError):
        return None


def _rank_view_keywords(
    db: sqlite3.Connection, view: PreparedMemory, query: MemoryQuery
) -> tuple[str, ...]:
    if not query.terms:
        return ()
    expression = " OR ".join(
        '"' + term.replace('"', '""') + '"' for term in query.terms
    )
    ranked = tuple(
        row[0]
        for row in db.execute(
            "SELECT id FROM keywords WHERE keywords MATCH ? ORDER BY bm25(keywords,0,4,2,0.5), rowid LIMIT 30",
            (expression,),
        )
    )
    return tuple(section_id for section_id in ranked if section_id in view.by_id)
