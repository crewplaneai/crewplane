"""Hybrid orchestration uses fixture numerics, not benchmark or relevance evidence."""

import asyncio
import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from rich.console import Console

from crewplane.architecture.contracts import CommandResult
from crewplane.artifacts.memory.scoring_assets import prepare_assets
from crewplane.cli.memory import preflight, recall, scoring
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.core.memory import policy
from crewplane.core.memory.scoring import RerankRequest, RerankResult, TokenOmission
from crewplane.core.preflight.source import PreflightWorkflowSource
from tests.helpers.hybrid_memory import (
    IDENTITY,
    enable_numerical_evaluation,
    install_cli_fixture,
    lexical_dense_result,
    lexical_rerank_result,
)
from tests.helpers.memory import compatible_lesson, initialize_memory
from tests.helpers.memory_scoring_assets import write_scoring_assets
from tests.helpers.platforms import requires_project_memory
from tests.helpers.project_memory import (
    evaluate_captured_roles,
    memory_config,
    memory_workflow,
)


@patch.object(recall, "resolve_recall", new=evaluate_captured_roles)
def compile_at(root, prompt="protected reads", review=None, variables=None):
    config = memory_config()
    return compile_workflow_preview(
        config,
        PreflightWorkflowSource.from_workflow(
            memory_workflow(prompt, review), project_memory_enabled=True
        ),
        Console(),
        True,
        "read_only",
        root,
        runtime_variables=variables,
    )


@requires_project_memory
def test_missing_assets_use_read_only_lexical_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    enable_numerical_evaluation(monkeypatch)
    initialize_memory(
        tmp_path,
        compatible_lesson(title="protected reads", body="Retain protections."),
    )
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    preview = compile_at(tmp_path)
    assert not preview.has_errors()
    (selection,) = preview.memory_selections
    assert selection.retrieval_mode == "lexical"
    assert "Retain protections." in selection.rendered
    assert before == {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }


@requires_project_memory
def test_production_preview_awaits_recall_while_local_search_stays_lexical(
    tmp_path, monkeypatch
):
    initialize_memory(
        tmp_path, compatible_lesson(title="Protected reads", body="Retain protections.")
    )
    install_cli_fixture(monkeypatch, evaluate_numerical=False)
    assets = Mock(wraps=preflight.use_prepared_assets)
    monkeypatch.setattr(preflight, "use_prepared_assets", assets)

    preview = compile_workflow_preview(
        memory_config(),
        PreflightWorkflowSource.from_workflow(
            memory_workflow("protected reads"), project_memory_enabled=True
        ),
        Console(),
        True,
        "read_only",
        tmp_path,
    )
    selection = asyncio.run(
        preflight.search_memory(
            tmp_path, "protected reads", memory_config().settings.memory
        )
    )

    assert not preview.has_errors(), preview.diagnostics
    (planned,) = preview.memory_selections
    assets.assert_not_called()
    assert preview.pending_memory_roles == 1 and preview.workflow_signature is None
    assert planned.retrieval_mode == "none" and not planned.rendered
    assert selection.retrieval_mode == "lexical"
    assert "Retain protections." in selection.rendered


@requires_project_memory
@pytest.mark.parametrize(
    ("title", "prompt", "variables"),
    [
        (None, "protected reads", {}),
        ("protected reads", "the and", {}),
        ("protected reads", "th{{var:suffix}}", {"suffix": "e"}),
        ("work", "the and", {}),
    ],
)
def test_no_inference_paths_do_not_inspect_assets(
    tmp_path: Path, monkeypatch, title, prompt, variables
):
    lessons = (
        (compatible_lesson(title=title, body="Retain protections."),) if title else ()
    )
    initialize_memory(tmp_path, *lessons)

    def forbidden(*args):
        del args
        raise AssertionError("must not inspect numerical assets")

    enable_numerical_evaluation(monkeypatch)
    monkeypatch.setattr(preflight, "use_prepared_assets", forbidden)
    preview = compile_at(tmp_path, prompt, variables=variables)
    assert not preview.has_errors(), preview.diagnostics
    (selection,) = preview.memory_selections
    assert selection.numerical_identity is None
    assert selection.retrieval_mode == ("lexical" if title else "none")
    assert [
        section.markdown.removeprefix("- ").partition(":")[0]
        for section in selection.selected
    ] == (["work"] if title == "work" else [])


@requires_project_memory
def test_joined_prompt_words_remain_eligible_under_term_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    initialize_memory(
        tmp_path,
        compatible_lesson(title="left0right0", body="Retain the left0right0 rule."),
    )
    install_cli_fixture(monkeypatch)
    for index in range(160):
        (tmp_path / f"f{index}").write_bytes(f"right{index}".encode())
    prompt = " ".join(f"left{index}{{{{file:f{index}}}}}" for index in range(160))

    preview = compile_at(tmp_path, prompt)

    assert not preview.has_errors(), preview.diagnostics
    (selection,) = preview.memory_selections
    expected_terms = tuple(f"left{index}right{index}" for index in range(160))
    assert "Retain the left0right0 rule." in selection.rendered
    assert (
        selection.query.terms
        == selection.query.facets[0].terms
        == (*expected_terms, "work")
    )
    assert selection.query.task_terms == set(expected_terms)
    assert not selection.query.exclusions


@requires_project_memory
def test_multiple_roles_share_phases_and_one_released_snapshot(
    tmp_path: Path, monkeypatch
):
    initialize_memory(
        tmp_path, compatible_lesson(title="protected reads", body="Retain protections.")
    )
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    enable_numerical_evaluation(monkeypatch)
    monkeypatch.setattr(
        preflight, "use_prepared_assets", Mock(return_value=nullcontext(assets))
    )
    calls = []

    async def dense(request, assets, remaining):
        del assets, remaining
        calls.append(("dense", len(request.facets)))
        (tmp_path / ".crewplane/memory/lesson-0.md").unlink()
        return lexical_dense_result(request)

    async def rerank(command, *args):
        del args
        payload = json.loads(Path(command[-2]).read_bytes())
        request = RerankRequest.model_validate(payload["request"])
        calls.append(("rerank", len({pair.role_id for pair in request.pairs})))
        return CommandResult(0, lexical_rerank_result(request).model_dump_json(), "")

    validations = []
    validate = RerankResult.validate_request

    def validate_batch(result, request):
        validations.append(len({pair.role_id for pair in request.pairs}))
        validate(result, request)

    monkeypatch.setattr(preflight, "score_dense", dense)
    monkeypatch.setattr(scoring, "run_command_once", rerank)
    monkeypatch.setattr(RerankResult, "validate_request", validate_batch)
    preview = compile_at(tmp_path, "protected reads", "protected reads")
    assert not preview.has_errors(), preview.diagnostics
    assert calls == [("dense", 1), ("rerank", 1)]
    assert validations and all(count == 1 for count in validations)
    assert all(
        "Retain protections." in selection.rendered
        for selection in preview.memory_selections
    )
    assert not (tmp_path / ".crewplane/memory/lesson-0.md").exists()


@requires_project_memory
def test_aggregate_rerank_input_falls_back_before_scorer_handoff(tmp_path, monkeypatch):
    from tests.helpers.project_memory import markdown_role

    install_cli_fixture(monkeypatch)
    # Dense sends one passage. Reranking would send the full passage for each role.
    monkeypatch.setattr(policy, "SCORING_MEMORY_BYTES", 8 * 1024)
    role = markdown_role(
        "protected reads first",
        compatible_lesson(title="protected reads", body="Retain protections. " * 40),
    )
    roles = tuple(
        replace(
            role,
            node_id=f"role-{index}",
            query=markdown_role(f"protected reads term{index}").query,
        )
        for index in range(4)
    )
    rerank = AsyncMock(wraps=preflight.score_rerank)
    monkeypatch.setattr(preflight, "score_rerank", rerank)

    selections = asyncio.run(preflight.score_roles(roles, tmp_path, False))

    rerank.assert_not_awaited()
    assert all(s.retrieval_mode == "lexical" for s in selections)
    assert all("Retain protections." in s.rendered for s in selections)
    assert all("Semantic scorer unavailable" in s.diagnostic for s in selections)


def test_deadline_is_not_restarted_between_phases(tmp_path: Path, monkeypatch):
    from tests.helpers.project_memory import markdown_role

    role = markdown_role(
        "protected reads",
        compatible_lesson(title="protected reads", body="Retain protections."),
    )
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(preflight, "time", clock)
    monkeypatch.setattr(policy, "time", clock)

    def prepared(root, deadline):
        assert root == tmp_path
        assert deadline == 0.5
        return nullcontext(SimpleNamespace(identity=IDENTITY))

    monkeypatch.setattr(preflight, "use_prepared_assets", prepared)
    monkeypatch.setattr(preflight, "SCORING_TIMEOUT_SECONDS", 1)

    async def dense(request, assets, remaining):
        del assets
        assert remaining == 0.5
        now[0] = 0.5
        return lexical_dense_result(request)

    async def forbidden(*args):
        del args
        raise AssertionError("deadline must prevent the second phase")

    monkeypatch.setattr(preflight, "score_dense", dense)
    monkeypatch.setattr(preflight, "score_rerank", forbidden)
    (selection,) = asyncio.run(
        preflight.score_roles((role,), tmp_path, False, evaluate_numerical=True)
    )
    assert selection.retrieval_mode == "lexical"
    assert "Retain protections." in selection.rendered


def test_incomplete_dense_result_does_not_refresh_vector_cache(tmp_path, monkeypatch):
    from tests.helpers.project_memory import markdown_role

    install_cli_fixture(monkeypatch)
    role = markdown_role(
        "protected reads",
        compatible_lesson(title="protected reads", body="Retain protections."),
    )

    async def incomplete_dense(request, assets, remaining):
        del assets, remaining
        return lexical_dense_result(request).model_copy(update={"rankings": ()})

    store = Mock()
    monkeypatch.setattr(preflight, "score_dense", incomplete_dense)
    monkeypatch.setattr(preflight, "store_vectors", store)

    (selection,) = asyncio.run(preflight.score_roles((role,), tmp_path, True))

    store.assert_not_called()
    assert selection.retrieval_mode == "lexical"
    assert "Retain protections." in selection.rendered
    assert "Semantic scorer unavailable" in selection.diagnostic


@requires_project_memory
def test_reranker_token_omission_is_frozen_separately_from_rejection(
    tmp_path, monkeypatch
):
    initialize_memory(
        tmp_path,
        compatible_lesson(title="Protected reads", body="Retain protections."),
        compatible_lesson(title="Protected writes", body="Reject unsafe writes."),
    )
    install_cli_fixture(monkeypatch)

    async def rerank(request, assets, remaining):
        del assets, remaining
        result = lexical_rerank_result(request)
        omitted, rejected = result.scores
        return result.model_copy(
            update={
                "scores": (rejected.model_copy(update={"score": -100.0}),),
                "omissions": (
                    TokenOmission(input_id=omitted.pair_id, observed_tokens=8193),
                ),
            }
        )

    monkeypatch.setattr(preflight, "score_rerank", rerank)
    preview = compile_at(tmp_path, "protected reads and writes")
    assert not preview.has_errors(), preview.diagnostics
    (selection,) = preview.memory_selections
    (omitted,) = [rank for rank in selection.ranks if rank.rerank_omission]
    assert omitted.rerank_omission.observed_tokens == 8193
    assert omitted.section_id not in selection.rejected
    assert len(selection.rejected) == 1
    assert "combined token limit" in selection.diagnostic


@requires_project_memory
def test_reranker_cap_exclusions_are_frozen_separately_from_rejection(
    tmp_path, monkeypatch
):
    initialize_memory(
        tmp_path,
        *(
            compatible_lesson(title=f"Protected reads {i}", body=f"Apply check {i}.")
            for i in range(21)
        ),
    )
    install_cli_fixture(monkeypatch)
    preview = compile_at(tmp_path, "protected reads")
    assert not preview.has_errors(), preview.diagnostics
    (selection,) = preview.memory_selections
    assert len(selection.ranks) == 21
    (excluded,) = [rank for rank in selection.ranks if rank.rerank_cap_excluded]
    assert excluded.section_id not in selection.rejected
    assert not excluded.rerank_omission
    assert selection.model_validate_json(selection.model_dump_json()) == selection
