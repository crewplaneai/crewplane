import asyncio
import base64
import os
import stat
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest
from markdown_it import MarkdownIt

from crewplane.artifacts.memory import index
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory import preflight
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.scoring import SectionVector
from crewplane.core.memory.sections import MarkdownSection, SectionBudget
from crewplane.core.memory.settings import MemorySettings
from tests.helpers.hybrid_memory import (
    IDENTITY,
    install_cli_fixture,
    lexical_dense_result,
)
from tests.helpers.memory import sqlite_fts5_or_skip
from tests.helpers.platforms import requires_project_memory


@requires_project_memory
@pytest.mark.parametrize("writable", [False, True])
def test_expanded_corpus_over_budget_cannot_publish_a_partial_index(
    tmp_path, monkeypatch, writable
):
    path = initialize_directory(tmp_path)
    path.write_text("# Project memory\n\n- Only on Linux, keep this.\n")
    path.with_name("topic.md").write_text("- Keep this too.\n")
    monkeypatch.setattr(index, "SectionBudget", lambda: SectionBudget(500))
    snapshot = capture_snapshot(tmp_path)
    with pytest.raises(ValueError, match="Expanded Markdown sections"):
        index.prepare_memory(snapshot, writable)
    if writable and index.SQLITE_AVAILABLE:
        import sqlite3

        with closing(
            sqlite3.connect(tmp_path / ".crewplane/cache/memory-index.sqlite3")
        ) as db:
            assert not db.execute(
                "SELECT name FROM sqlite_master WHERE name='generation'"
            ).fetchone()
    else:
        assert not (tmp_path / ".crewplane/cache").exists()


@requires_project_memory
@pytest.mark.parametrize("kind", ["lines", "inline markup"])
def test_dense_markdown_is_rejected_before_commonmark_parser(
    tmp_path, monkeypatch, kind
):
    path = initialize_directory(tmp_path)
    path.write_bytes(b"# A\n" * 1_000_000 if kind == "lines" else b"*x* " * 100_000)
    snapshot = capture_snapshot(tmp_path)

    def forbidden(*args):
        del args
        pytest.fail("Dense Markdown reached the token parser")

    monkeypatch.setattr(MarkdownIt, "parse", forbidden)
    with pytest.raises(ValueError, match="per-file .* limit"):
        index.prepare_memory(snapshot, False)


@requires_project_memory
@pytest.mark.parametrize("rebuild", [False, True], ids=["readonly", "rebuild"])
def test_corrupt_or_missing_index_uses_current_markdown(tmp_path, rebuild):
    if rebuild:
        sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_text("- For retries, use current deadlines.")
    snapshot = capture_snapshot(tmp_path)
    cache = index.cache_path(tmp_path, True)
    cache.write_bytes(b"corrupt database")
    readonly = index.prepare_memory(snapshot, False)
    assert (
        readonly.engine == "memory"
        and "use current deadlines." in readonly.sections[0].content
    )
    assert cache.read_bytes() == b"corrupt database"
    if not rebuild:
        return
    writable = index.prepare_memory(snapshot, True)
    assert writable.engine == "fts5" and writable.sections == readonly.sections
    cache.unlink()
    assert index.prepare_memory(snapshot, True) == writable


@requires_project_memory
@pytest.mark.race
@pytest.mark.parametrize("change", ["index-replaced", "sidecar-created"])
def test_repair_leaves_changed_destination_alone(tmp_path, monkeypatch, change):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_bytes(b"- For retries, use current deadlines.")
    snapshot = capture_snapshot(tmp_path)
    cache = index.cache_path(tmp_path, True)
    cache.write_bytes(b"corrupt database")
    displaced = cache.with_name("displaced")
    sidecar = cache.with_name(cache.name + "-journal")
    parse = index.section_markdown

    def change_destination(path, data, budget):
        if change == "index-replaced" and not displaced.exists():
            cache.rename(displaced)
            cache.write_bytes(b"replacement")
        elif change == "sidecar-created" and not sidecar.exists():
            sidecar.write_bytes(b"concurrent journal")
        return parse(path, data, budget)

    monkeypatch.setattr(index, "section_markdown", change_destination)
    view = index.prepare_memory(snapshot, True)

    assert view.engine == "memory"
    assert view.diagnostic == "The index changed during repair."
    assert "use current deadlines." in view.sections[0].content
    if change == "index-replaced":
        assert cache.read_bytes() == b"replacement"
        assert set(cache.parent.iterdir()) == {cache, displaced}
    else:
        assert cache.read_bytes() == b"corrupt database"
        assert sidecar.read_bytes() == b"concurrent journal"
        assert set(cache.parent.iterdir()) == {cache, sidecar}


@requires_project_memory
def test_cached_and_fresh_sections_share_budget_during_refresh(tmp_path, monkeypatch):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_bytes(b"# Project memory\n\n- Only on Linux, keep this.\n")
    old_snapshot = capture_snapshot(tmp_path)
    initial = index.prepare_memory(old_snapshot, True)
    cache = index.cache_path(tmp_path, False)
    before = cache.read_bytes()
    path.with_name("topic.md").write_bytes(b"- Keep this too.\n")
    new_snapshot = capture_snapshot(tmp_path)
    monkeypatch.setattr(index, "SectionBudget", lambda: SectionBudget(500))

    assert index.prepare_memory(old_snapshot, False) == initial
    with pytest.raises(ValueError, match="Expanded Markdown sections"):
        index.prepare_memory(new_snapshot, True)

    assert cache.read_bytes() == before
    assert set(cache.parent.iterdir()) == {cache}
    assert index.prepare_memory(old_snapshot, False) == initial


@requires_project_memory
@pytest.mark.parametrize("precreated", [False, True])
def test_index_keeps_private_markdown_owner_only_under_a_shared_umask(
    tmp_path, precreated
):
    sqlite = sqlite_fts5_or_skip()
    source = initialize_directory(tmp_path)
    source.write_bytes(b"- Keep the private billing ledger.")
    snapshot = capture_snapshot(tmp_path)
    cache = tmp_path / ".crewplane/cache/memory-index.sqlite3"
    previous = os.umask(0o022)
    try:
        assert index.prepare_memory(snapshot, False).engine == "memory"
        assert not cache.parent.exists()
        if precreated:
            index.cache_path(tmp_path, True).touch(mode=0o644)
        assert index.prepare_memory(snapshot, True).engine == "fts5"
        with closing(sqlite.connect(cache)) as db:
            db.execute("DELETE FROM files")
            journal = cache.with_name(cache.name + "-journal")
            assert stat.S_IMODE(journal.stat().st_mode) == 0o600
            db.rollback()
    finally:
        os.umask(previous)
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert index.prepare_memory(snapshot, False).engine == "fts5"


@requires_project_memory
@pytest.mark.parametrize("use_index", [False, True], ids=["in-memory", "indexed"])
def test_only_the_bullet_using_a_reference_matches_its_target(tmp_path, use_index):
    if use_index:
        sqlite_fts5_or_skip()
    root = initialize_directory(tmp_path)
    topic = root.parent / "fulfillment" / "release.md"
    topic.parent.mkdir()
    topic.write_bytes(
        b"- Before deployment, follow the [runbook][ops] and check staging metrics.\n"
        b"- Label [invoices][bills].\n\n  [bills]: receipts.md\n  [ops]: quasar-rollout.md\n"
    )
    view = index.prepare_memory(capture_snapshot(tmp_path), use_index)
    queries = {
        term: build_query(
            (QueryContribution(kind="literal", source="task", text=term),)
        )
        for term in ("quasar-rollout", "receipts", "fulfillment")
    }

    view, ranks = index.keyword_rankings(tmp_path, view, queries)

    assert view.engine == ("fts5" if use_index else "memory")
    assert [view.by_id[key].line for key in ranks["quasar-rollout"]] == [1]
    assert [view.by_id[key].line for key in ranks["receipts"]] == [2]
    assert not ranks["fulfillment"]
    invoices = view.by_id[ranks["receipts"][0]]
    assert "receipts.md" in invoices.encoder_text
    assert "quasar-rollout" not in invoices.encoder_text
    assert "quasar-rollout" in invoices.markdown


@requires_project_memory
def test_fts_keeps_the_exact_identifier_among_punctuation_variants(tmp_path):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    variants = [
        f"- For billing tenant {tenant}, the old HTTP method is `invoice.settle`."
        for tenant in range(30)
    ]
    exact = (
        "- For the Python worker, call `invoice_settle` for queue dispatch. "
        "Before acknowledging the batch, verify its settlement status, "
        "record the result and preserve the reconciliation details."
    )
    path.write_bytes("\n\n".join([*variants, exact]).encode())
    view = index.prepare_memory(capture_snapshot(tmp_path), True)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="invoice_settle"),)
    )

    view, ranks = index.keyword_rankings(tmp_path, view, {"task": query})

    assert view.engine == "fts5"
    assert "Python worker" in view.by_id[ranks["task"][0]].content


@requires_project_memory
def test_empty_rankings_keep_matching_view_but_stale_view_uses_frozen_markdown(
    tmp_path,
):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_bytes(b"- Deadline: Use monotonic checks.")
    old = index.prepare_memory(capture_snapshot(tmp_path), True)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="monotonic"),)
    )

    assert index.keyword_rankings(tmp_path, old, {}) == (old, {})
    with pytest.raises(TimeoutError, match="Whole memory compilation deadline"):
        index.keyword_rankings(tmp_path, old, {"task": query}, deadline=0.0)

    path.write_bytes(b"- Backoff: Use jitter.")
    current = index.prepare_memory(capture_snapshot(tmp_path), True)
    assert index.keyword_rankings(tmp_path, current, {"task": query}) == (
        current,
        {"task": ()},
    )
    effective, ranks = index.keyword_rankings(tmp_path, old, {"task": query})
    assert effective.engine == "memory"
    assert effective.snapshot_id == old.snapshot_id
    assert effective.diagnostic == (
        "Prepared SQLite generation changed. Using frozen Markdown."
    )
    assert ranks == {"task": (old.sections[0].identity,)}


@requires_project_memory
def test_missing_fts5_uses_frozen_lexical_engine(tmp_path, monkeypatch):
    sqlite = pytest.importorskip("sqlite3")
    path = initialize_directory(tmp_path)
    path.write_text("- Retry: Use one deadline.")

    def unavailable(*args, **kwargs):
        del args, kwargs
        raise sqlite.OperationalError("no such module: fts5")

    monkeypatch.setattr(sqlite, "connect", unavailable)
    snapshot = capture_snapshot(tmp_path)
    view = index.prepare_memory(snapshot, True)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="deadline"),)
    )
    view, ranks = index.keyword_rankings(tmp_path, view, {"task": query})
    assert view.engine == "memory" and ranks["task"] == (view.sections[0].identity,)


@requires_project_memory
@pytest.mark.race
def test_concurrent_generations_only_return_requested_files(tmp_path):
    path = initialize_directory(tmp_path)
    path.write_text("- Deadline: Old procedure.")
    old = capture_snapshot(tmp_path)
    path.write_text("- Deadline: New procedure.")
    new = capture_snapshot(tmp_path)
    barrier = Barrier(2)
    query = build_query(
        (QueryContribution(kind="literal", source="task", text="deadline"),)
    )

    def prepare(snapshot):
        view = index.prepare_memory(snapshot, True)
        barrier.wait(timeout=10)
        effective, ranks = index.keyword_rankings(tmp_path, view, {"task": query})
        assert ranks["task"] == (view.sections[0].identity,)
        return effective

    with ThreadPoolExecutor(2) as pool:
        first, last = pool.map(prepare, (old, new))
    assert "Old procedure." in first.sections[0].content
    assert "New procedure." in last.sections[0].content


@requires_project_memory
def test_warm_search_reuses_exact_encoder_inputs_and_evicts_changed_scope_and_removals(
    tmp_path, monkeypatch
):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_text("# Project memory\n\n- Only on Linux. Use deadline checks.")
    sibling = path.with_name("other.md")
    sibling.write_text("- Deadline settings: Set defaults.")
    install_cli_fixture(monkeypatch)
    calls = []

    async def dense(request, assets, remaining):
        del assets, remaining
        calls.append((set(w.text for w in request.windows), len(request.reuse)))
        return lexical_dense_result(request)

    monkeypatch.setattr(preflight, "score_dense", dense)

    def search():
        return asyncio.run(
            preflight.search_memory(tmp_path, "deadline", MemorySettings())
        )

    assert search().retrieval_mode == "hybrid_reranked"
    assert len(calls[-1][0]) == 2
    assert search().retrieval_mode == "hybrid_reranked" and calls[-1] == (set(), 2)
    path.write_text(path.read_text().replace("Only on Linux.", "On Linux v2 only."))
    updated = search()
    assert calls[-1][1] == 1 and len(calls[-1][0]) == 1
    assert "Only on Linux." not in updated.rendered
    sibling.unlink()
    final = search()
    assert calls[-1] == (set(), 1) and "Set defaults." not in final.rendered
    cached = index.reusable_vectors(
        tmp_path, final.snapshot_id, digest_payload(IDENTITY.model_dump())
    )
    assert len(cached) == 1


@pytest.mark.parametrize(
    "values", [(0.0,) * 1024, (float("nan"),) + (0.0,) * 1023, (1.0,) * 1023]
)
def test_invalid_cached_vector_is_rejected(values):
    raw = struct.pack(f"<{len(values)}f", *values)
    with pytest.raises(ValueError):
        SectionVector(
            input_id="1" * 64, model="a" * 64, data=base64.b64encode(raw).decode()
        )


@requires_project_memory
@pytest.mark.parametrize(
    "damage",
    ["missing-keywords", "changed-keywords", "missing-file", "foreign-section"],
)
def test_inconsistent_committed_generation_is_disposable(tmp_path, damage):
    sqlite = sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_text("- Deadline: Use monotonic checks.")
    path.with_name("other.md").write_text("- Charge: Keep idempotency keys.")
    snapshot = capture_snapshot(tmp_path)
    initial = index.prepare_memory(snapshot, True)
    dbpath = index.cache_path(tmp_path, False)
    with closing(sqlite.connect(dbpath)) as db, db:
        if damage == "missing-keywords":
            db.execute("DELETE FROM keywords")
        elif damage == "changed-keywords":
            db.execute("UPDATE keywords SET heading='foreign' WHERE rowid=1")
        elif damage == "missing-file":
            db.execute("DELETE FROM files WHERE path='other.md'")
        else:
            db.execute(
                "UPDATE files SET (sections,checksum)=(SELECT sections,checksum FROM files WHERE path='other.md') WHERE path='MEMORY.md'"
            )
    before = dbpath.read_bytes()
    advisory = index.prepare_memory(snapshot, False)
    assert advisory.engine == "memory" and advisory.sections == initial.sections
    assert dbpath.read_bytes() == before
    assert index.prepare_memory(snapshot, True) == initial
    assert index.prepare_memory(snapshot, False) == initial


@requires_project_memory
def test_warm_legacy_parser_cache_rebuilds_identical_source_into_bullets(
    tmp_path, monkeypatch
):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    path.write_text("- Use the original claim token.\n- Verify lease expiry.\n")
    snapshot = capture_snapshot(tmp_path)
    legacy = replace(snapshot, parser="commonmark-sections-v61")

    def legacy_section(path, data, budget):
        from hashlib import sha256

        whole_file = MarkdownSection(
            path=path,
            line=1,
            headings=(),
            scope="",
            markdown=data.decode().rstrip(),
            source_hash=sha256(data).hexdigest(),
        )
        budget.charge_section(whole_file)
        return (whole_file,)

    with monkeypatch.context() as patch:
        patch.setattr(index, "section_markdown", legacy_section)
        warm_legacy = index.prepare_memory(legacy, True)
    assert warm_legacy.engine == "fts5"
    assert len(warm_legacy.sections) == 1
    read_only = index.prepare_memory(snapshot, False)
    assert read_only.engine == "memory"
    rebuilt = index.prepare_memory(snapshot, True)
    assert rebuilt.engine == "fts5"
    assert rebuilt.sections == read_only.sections
    assert tuple(section.line for section in rebuilt.sections) == (1, 2)
    assert tuple(section.markdown for section in rebuilt.sections) == (
        "- Use the original claim token.",
        "- Verify lease expiry.",
    )


@requires_project_memory
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_tied_selection_is_title_invariant_for_warm_rebuilt_and_fallback_index(
    tmp_path, encoding
):
    sqlite_fts5_or_skip()
    path = initialize_directory(tmp_path)
    body = "".join(
        f"- For queueTie, retain option {letter}.\n" for letter in "abcdefgh"
    )
    previous = None
    for title in ("", "# Project memory\n\n", ""):
        path.write_bytes((title + body).encode(encoding))
        cold = asyncio.run(
            preflight.search_memory(tmp_path, "queueTie", MemorySettings(max_records=5))
        )
        warm = asyncio.run(
            preflight.search_memory(tmp_path, "queueTie", MemorySettings(max_records=5))
        )
        cache = index.cache_path(tmp_path, False)
        cache.unlink()
        rebuilt = asyncio.run(
            preflight.search_memory(tmp_path, "queueTie", MemorySettings(max_records=5))
        )
        cache.unlink()
        snapshot = capture_snapshot(tmp_path)
        fallback = index.prepare_memory(snapshot, False)
        query = build_query(
            (QueryContribution(kind="literal", source="task", text="queueTie"),)
        )
        effective, ranks = index.keyword_rankings(tmp_path, fallback, {"task": query})
        assert effective.engine == "memory"
        assert [
            effective.by_id[key].markdown for key in ranks["task"]
        ] == body.splitlines()
        for result in (cold, warm, rebuilt):
            assert result.lexical_engine == "fts5"
            assert [s.markdown for s in result.selected] == body.splitlines()[:5]
            assert [s.line for s in result.selected] == list(
                range(3 if title else 1, 8 if title else 6)
            )
        current = tuple(s.identity for s in rebuilt.selected)
        if previous is not None:
            assert current != previous
        previous = current
