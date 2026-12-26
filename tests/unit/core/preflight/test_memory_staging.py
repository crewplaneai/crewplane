from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.console import Console

from crewplane.bootstrap import build_runtime_config_snapshot
from crewplane.core.memory import policy
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.query import MemoryQuery, token_edge, trailing_token_context
from crewplane.core.memory.retrieval import fuse_candidates, select_sections
from crewplane.core.preflight import (
    PreflightCompileOptions,
    PreflightWorkflowSource,
)
from crewplane.core.preflight import (
    memory as preflight_memory,
)
from crewplane.core.preflight.compiler import (
    capture_preflight,
    compile_preflight_preview,
    finalize_preflight,
)
from crewplane.core.preflight.staging import CapturedCompilation
from tests.helpers.memory import compatible_lesson
from tests.helpers.project_memory import (
    markdown_memory,
    memory_config,
    memory_plan,
    memory_workflow,
)


def capture(tmp_path):
    config = memory_config()
    runtime = build_runtime_config_snapshot(
        config, Console(), no_live=True, project_root=tmp_path
    ).snapshot
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Do not change {{file:request.txt}}")
    )
    options = PreflightCompileOptions(
        tmp_path,
        tmp_path / ".crewplane",
        memory_snapshot=markdown_memory(
            compatible_lesson(
                title="protected reads", body="Retain the existing protected reads."
            )
        ),
    )
    return source, config, runtime, options


def test_capture_does_not_finalize_or_reread_sources(tmp_path: Path):
    path = tmp_path / "request.txt"
    path.write_bytes(b"protected reads")
    captured = capture_preflight(*capture(tmp_path))
    assert isinstance(captured, CapturedCompilation)
    assert not hasattr(captured, "workflow_signature")
    path.write_bytes(b"different input after capture")
    (role,) = captured.memory_roles
    assert "protected reads" in role.query.text
    selections = (select_role_sections(role),)
    preview = finalize_preflight(captured, selections)
    assert not preview.has_errors()
    assert b"protected reads" in preview.static_file_payloads.values()
    plan = memory_plan(preview, tmp_path)
    path.unlink()
    assert type(plan).model_validate_json(plan.model_dump_json()) == plan


def test_captured_file_text_cache_is_shared_by_roles_but_not_by_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "request.txt"
    path.write_bytes(b"first capture")
    _, config, runtime, options = capture(tmp_path)
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Read {{file:request.txt}}.", "Review {{file:request.txt}}.")
    )
    decode = Mock(wraps=preflight_memory.bounded_captured_text)
    monkeypatch.setattr(preflight_memory, "bounded_captured_text", decode)

    first = capture_preflight(source, config, runtime, options)
    assert [role.role for role in first.memory_roles] == ["executor", "reviewer"]
    assert all(role.corpus is options.memory_snapshot for role in first.memory_roles)
    assert all("first capture" in role.query.text for role in first.memory_roles)
    decode.assert_called_once_with(b"first capture", options.memory_deadline)

    path.write_bytes(b"second capture")
    second = capture_preflight(source, config, runtime, options)
    assert all("second capture" in role.query.text for role in second.memory_roles)
    assert [call.args[0] for call in decode.call_args_list] == [
        b"first capture",
        b"second capture",
    ]


def test_unavailable_snapshot_keeps_empty_queries_in_role_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, config, runtime, options = capture(tmp_path)
    assert options.memory_snapshot is not None
    unavailable = replace(options.memory_snapshot, status="unavailable")
    options = replace(options, memory_snapshot=unavailable)
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Execute.", "Review.")
    )
    inputs = Mock(
        side_effect=AssertionError("Unavailable memory must not capture inputs.")
    )
    monkeypatch.setattr(preflight_memory, "iter_node_render_token_occurrences", inputs)

    captured = capture_preflight(source, config, runtime, options)

    assert [role.role for role in captured.memory_roles] == ["executor", "reviewer"]
    assert all(role.corpus is unavailable for role in captured.memory_roles)
    assert all(role.query == MemoryQuery() for role in captured.memory_roles)
    inputs.assert_not_called()


def test_captured_file_hint_tuple_preserves_utf8_across_decoder_chunks():
    limit = policy.MAX_QUERY_CHARS
    payload = b"x" * (4 * limit - 1) + "界".encode() + b"\xff" + "é".encode()
    decoded = payload.decode("utf-8", errors="replace")
    tail = decoded[limit:]

    captured = preflight_memory.bounded_captured_text(payload, None)

    assert type(captured) is tuple
    assert captured == (
        decoded[:limit],
        len(decoded),
        token_edge(tail),
        trailing_token_context(tail),
        tail[-2:],
    )


def select_role_sections(role):
    ranks = fuse_candidates(
        role, LexicalCorpus(role.corpus.sections).rank(role.query), ()
    )
    return select_sections(role, ranks, tuple(r.section_id for r in ranks), "lexical")


def test_direct_core_compile_freezes_lexical_recall(tmp_path: Path):
    (tmp_path / "request.txt").write_bytes(b"protected reads")
    source, config, runtime, options = capture(tmp_path)
    assert options.memory_snapshot is not None
    options = replace(
        options, memory_snapshot=replace(options.memory_snapshot, engine="fts5")
    )

    preview = compile_preflight_preview(source, config, runtime, options)

    assert not preview.has_errors(), preview.diagnostics
    assert preview.workflow_signature is not None
    (selection,) = preview.memory_selections
    assert selection.retrieval_mode == "lexical"
    assert selection.lexical_engine == "memory"
    assert "Retain the existing protected reads." in selection.rendered


def test_direct_core_compile_stops_before_the_next_role_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, config, runtime, options = capture(tmp_path)
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Keep the protected reads.", "Check cache invalidation.")
    )
    options = replace(options, memory_deadline=1.0)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(policy, "time", SimpleNamespace(monotonic=clock))
    rank = LexicalCorpus.rank
    queries_started = 0

    def finish_query(corpus: LexicalCorpus, query: MemoryQuery) -> tuple[str, ...]:
        nonlocal queries_started
        queries_started += 1
        result = rank(corpus, query)
        clock.return_value = 1.0
        return result

    monkeypatch.setattr(LexicalCorpus, "rank", finish_query)

    with pytest.raises(
        TimeoutError, match="Whole memory compilation deadline exceeded"
    ):
        compile_preflight_preview(source, config, runtime, options)

    assert queries_started == 1


def test_finalization_requires_captured_role_results(tmp_path: Path):
    (tmp_path / "request.txt").write_bytes(b"protected reads")
    captured = capture_preflight(*capture(tmp_path))
    with pytest.raises(ValueError, match="captured memory roles"):
        finalize_preflight(captured, ())


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"rendered": "No sections selected"}, "complete rendered sections"),
        ({"max_records": 1}, "captured role inputs"),
        ({}, "captured role eligibility"),
        ({"retrieval_mode": "model", "duplicates": ("unknown",)}, "Markdown snapshot"),
    ],
)
def test_finalization_reports_first_selection_error(tmp_path: Path, changes, error):
    (tmp_path / "request.txt").write_bytes(b"protected reads")
    captured = capture_preflight(*capture(tmp_path))
    (role,) = captured.memory_roles
    selection = select_sections(role).model_copy(update=changes)

    with pytest.raises(ValueError, match=error):
        finalize_preflight(captured, (selection,))


@pytest.mark.parametrize("selected", [True, False])
def test_finalization_rejects_results_from_another_snapshot(tmp_path, selected):
    (tmp_path / "request.txt").write_bytes(b"protected reads")
    captured = capture_preflight(*capture(tmp_path))
    (role,) = captured.memory_roles
    other = replace(
        role,
        corpus=markdown_memory(
            compatible_lesson(title="Protected reads", body="Different file.")
        ),
    )
    wrong = select_role_sections(other) if selected else select_sections(other)
    with pytest.raises(ValueError, match="snapshot"):
        finalize_preflight(captured, (wrong,))
    correct = select_role_sections(role)
    preview = finalize_preflight(captured, (correct,))
    assert (
        "Retain the existing protected reads." in preview.memory_selections[0].rendered
    )
