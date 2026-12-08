import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest
from rich.console import Console

from crewplane.artifacts.memory import asset_installation, index, selections
from crewplane.bootstrap import build_runtime_config_snapshot
from crewplane.cli.memory import preflight
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.cli.run.context import build_workflow_run_context
from crewplane.cli.run.preflight import compile_preview_async, compile_workflow_preview
from crewplane.core.memory import policy
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.retrieval import RoleRetrieval
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.core.preflight.source import (
    PreflightWorkflowSource,
    load_workflow_source_for_preflight,
)
from tests.helpers.foreach import (
    copy_foreach_fixture,
    workflow_document,
    write_workflow_document,
)
from tests.helpers.memory import sqlite_fts5_or_skip
from tests.helpers.platforms import requires_project_memory
from tests.helpers.project_memory import markdown_memory, memory_config, memory_workflow


@requires_project_memory
@pytest.mark.parametrize("engine", ["memory", "fts5"])
def test_lexical_compilation_stops_before_the_next_role_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    if engine == "fts5":
        sqlite_fts5_or_skip()
    else:
        monkeypatch.setattr(index, "SQLITE_AVAILABLE", False)
    path = initialize_directory(tmp_path)
    path.write_bytes(b"## Protected reads\n\nKeep reads inside the project root.\n")
    snapshot = preflight.prepare_project(tmp_path, True)
    assert snapshot.engine == engine
    monkeypatch.setattr(preflight, "prepare_project", Mock(return_value=snapshot))

    clock = _memory_compilation_clock(monkeypatch)
    target, name = (
        (index, "_rank_view_keywords") if engine == "fts5" else (LexicalCorpus, "rank")
    )
    rank = getattr(target, name)
    queries_started = 0

    def finish_query(*args, **kwargs):
        nonlocal queries_started
        queries_started += 1
        result = rank(*args, **kwargs)
        clock.return_value = preflight.SCORING_TIMEOUT_SECONDS
        return result

    monkeypatch.setattr(target, name, finish_query)
    _assert_memory_compilation_falls_back_at_deadline(tmp_path)

    assert queries_started == 1


@requires_project_memory
def test_empty_memory_compilation_stops_before_preparing_the_next_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_directory(tmp_path)
    snapshot = preflight.prepare_project(tmp_path, True)
    assert not snapshot.sections
    monkeypatch.setattr(preflight, "prepare_project", Mock(return_value=snapshot))
    clock = _memory_compilation_clock(monkeypatch)
    select_sections = preflight.select_sections
    selections_started = 0

    def finish_selection(role: RoleRetrieval) -> MemorySelection:
        nonlocal selections_started
        selection = select_sections(role)
        if role.corpus.status == "available":
            selections_started += 1
            clock.return_value = preflight.SCORING_TIMEOUT_SECONDS
        return selection

    monkeypatch.setattr(preflight, "select_sections", finish_selection)
    _assert_memory_compilation_falls_back_at_deadline(tmp_path)

    assert selections_started == 1


@requires_project_memory
def test_memory_compilation_stops_before_hashing_the_next_role_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = initialize_directory(tmp_path)
    path.write_bytes(b"## Protected reads\n\nKeep reads inside the project root.\n")
    snapshot = preflight.prepare_project(tmp_path, True)
    monkeypatch.setattr(preflight, "prepare_project", Mock(return_value=snapshot))
    clock = _memory_compilation_clock(monkeypatch)
    digest_payload = preflight.digest_payload
    query_keys_started = 0

    def finish_query_key(payload: tuple[object, ...]) -> str:
        nonlocal query_keys_started
        key = digest_payload(payload)
        if payload[0] != "unavailable":
            query_keys_started += 1
            clock.return_value = preflight.SCORING_TIMEOUT_SECONDS
        return key

    monkeypatch.setattr(preflight, "digest_payload", finish_query_key)
    _assert_memory_compilation_falls_back_at_deadline(tmp_path)

    assert query_keys_started == 1


def _memory_compilation_clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clock = Mock(return_value=0.0)
    fake_time = SimpleNamespace(monotonic=clock)
    monkeypatch.setattr(policy, "time", fake_time)
    monkeypatch.setattr(preflight, "time", fake_time)
    return clock


def _assert_memory_compilation_falls_back_at_deadline(root: Path) -> None:
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Keep the protected reads.", "Check cache invalidation."),
        project_memory_enabled=True,
    )
    preview = compile_workflow_preview(
        memory_config(), source, Console(), True, "read_only", root
    )

    assert not preview.has_errors(), preview.diagnostics
    assert preview.workflow_signature is not None
    executor, reviewer = preview.memory_selections
    assert executor.memory_status == reviewer.memory_status == "unavailable"
    assert executor.rendered == reviewer.rendered == ""
    messages = [diagnostic.message for diagnostic in preview.diagnostics]
    assert any(
        "Whole memory compilation deadline exceeded." in message for message in messages
    ), messages


def test_disabled_compilation_never_opens_a_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = memory_workflow("do work")
    task.memory = False
    config = memory_config()
    config.settings.memory = config.settings.memory.model_copy(update={"learn": True})
    snapshot = Mock(side_effect=AssertionError("must not inspect memory"))
    monkeypatch.setattr(preflight, "prepare_project", snapshot)
    preview = compile_workflow_preview(
        config,
        PreflightWorkflowSource.from_workflow(task),
        Console(),
        True,
        "read_only",
        tmp_path,
    )
    assert not preview.has_errors(), preview.diagnostics
    assert preview.memory_selections == []
    snapshot.assert_not_called()
    assert not (tmp_path / ".crewplane").exists()


@pytest.mark.parametrize("root_enabled", [False, True])
def test_single_snapshot_covers_enabled_foreach_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_enabled: bool
) -> None:
    path = copy_foreach_fixture(tmp_path)
    payload, body = workflow_document(path)
    payload["memory"] = root_enabled
    write_workflow_document(path, payload, body)
    child = tmp_path / "child.md"
    payload, body = workflow_document(child)
    payload["memory"] = True
    write_workflow_document(child, payload, body)
    (tmp_path / ".crewplane/memory").mkdir(parents=True)
    source = load_workflow_source_for_preflight(path, tmp_path)
    snapshot = Mock(return_value=markdown_memory())
    monkeypatch.setattr(preflight, "prepare_project", snapshot)
    preview = compile_workflow_preview(
        memory_config(),
        source,
        Console(),
        True,
        "read_only",
        tmp_path,
    )
    assert not preview.has_errors(), preview.diagnostics
    snapshot.assert_called_once_with(tmp_path, False, ANY)
    assert preview.foreach_templates[0].memory_selections
    assert bool(preview.memory_selections) is root_enabled
    assert not (tmp_path / ".crewplane/cache").exists()


@pytest.mark.parametrize("extractor", [None, "beta"])
def test_preflight_records_default_executor_even_with_an_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extractor: str | None
) -> None:
    config = memory_config()
    config.settings.memory = config.settings.memory.model_copy(
        update={"learn": True, "extractor": extractor}
    )
    snapshot = Mock(return_value=markdown_memory())
    monkeypatch.setattr(preflight, "prepare_project", snapshot)
    preview = compile_workflow_preview(
        config,
        PreflightWorkflowSource.from_workflow(
            memory_workflow("do work"), project_memory_enabled=True
        ),
        Console(),
        True,
        "read_only",
        tmp_path,
    )
    assert not preview.has_errors(), preview.diagnostics
    assert preview.default_memory_extractor == "alpha"
    snapshot.assert_called_once_with(tmp_path, False, ANY)


@pytest.mark.parametrize(
    "text", ["a" * 8192, "é" * 3000], ids=["oversized-literal", "utf8"]
)
@pytest.mark.parametrize("recall_available", [True, False])
def test_oversized_memory_preflight_stops_encoding_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, recall_available: bool
) -> None:
    prepare = (
        Mock(return_value=markdown_memory())
        if recall_available
        else Mock(side_effect=TimeoutError("Recall timed out."))
    )
    monkeypatch.setattr(preflight, "prepare_project", prepare)
    limit = 4096
    monkeypatch.setattr(selections, "MEMORY_PARENT_ARTIFACT_MAX_BYTES", limit)
    encode_string = json.encoder.encode_basestring

    def check_string(value: str) -> str:
        assert len(value) + 2 <= limit
        return encode_string(value)

    reject_plan_dump = Mock(
        side_effect=AssertionError("Size check eagerly dumped the execution plan")
    )

    def guarded_plan_size(
        plan: PreflightExecutionPlan, deadline: float | None = None
    ) -> int:
        with monkeypatch.context() as encoding:
            encoding.setattr(json.encoder, "encode_basestring", check_string)
            encoding.setattr(PreflightExecutionPlan, "model_dump", reject_plan_dump)
            return selections.memory_execution_plan_size(plan, deadline=deadline)

    monkeypatch.setattr(preflight, "memory_execution_plan_size", guarded_plan_size)
    config = memory_config()
    preview = compile_workflow_preview(
        config,
        PreflightWorkflowSource.from_workflow(
            memory_workflow(text), project_memory_enabled=True
        ),
        Console(),
        True,
        "read_only",
        tmp_path,
    )

    assert preview.workflow_signature is None
    assert any(
        "4096-byte limit" in diagnostic.message for diagnostic in preview.diagnostics
    )


@pytest.mark.race
def test_async_compilation_drains_snapshot_io_on_cancellation(tmp_path, monkeypatch):
    from threading import Event

    entered, release, done = Event(), Event(), Event()

    def wait_for_snapshot(root, writable, deadline):
        assert deadline is not None
        assert root == tmp_path and not writable
        entered.set()
        assert release.wait(10)
        done.set()
        return markdown_memory()

    monkeypatch.setattr(preflight, "prepare_project", wait_for_snapshot)

    async def scenario():
        config = memory_config()
        console = Console()
        context = build_workflow_run_context(
            config,
            PreflightWorkflowSource.from_workflow(
                memory_workflow("do work"), project_memory_enabled=True
            ),
            console,
            tmp_path,
        )
        runtime = build_runtime_config_snapshot(
            config, console, no_live=True, project_root=context.project_root
        )
        task = asyncio.create_task(compile_preview_async(context, runtime, "read_only"))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert done.is_set()
        assert not (tmp_path / ".crewplane").exists()

    asyncio.run(scenario())


def test_invalid_cache_location_reports_init_guidance(tmp_path, monkeypatch):
    monkeypatch.setattr(asset_installation, "resolve_release_profile", Mock())
    monkeypatch.setattr(
        asset_installation,
        "resolve_cache_root",
        Mock(side_effect=ValueError("unsafe cache")),
    )

    async def recall():
        async with preflight.use_prepared_assets(tmp_path, time.monotonic() + 30):
            pytest.fail("Used assets from an invalid cache")

    with pytest.raises(ValueError, match="unsafe cache.*crewplane memory init"):
        asyncio.run(recall())
