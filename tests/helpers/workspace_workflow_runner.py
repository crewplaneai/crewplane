from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from crewplane.architecture.contracts import CanonicalIntegrationConfig
from crewplane.architecture.ports import TerminalHistoryRead
from crewplane.cli.workflow_runner import execute_workflow_run
from crewplane.core.config import AgentConfig, Config, Settings
from crewplane.core.preflight import PreflightWorkflowSource
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.core.workflow.models import (
    PromptSegment,
    ProviderSpec,
    WorkflowNode,
    WorkflowPlan,
    workflow_payload_dict,
)
from crewplane.version import SCHEMA_VERSION
from tests.helpers.isolated_git import IsolatedGit
from tests.helpers.workspace_cli_cleanup import assert_cleanup_dry_run
from tests.helpers.workspace_workflow_fixtures import (
    BASE_APP_TEXT,
    assert_workspace_e2e_artifacts,
    resumed_succeeded_run,
    run_dirs,
    write_initial_failure_fixtures,
    write_success_fixtures,
)


class WorkspaceUnavailableArtifactsAdapter:
    create_store_calls = 0

    def canonicalize_options(
        self,
        implementation: str,
        resolved_identity: str,
        options: dict[str, Any] | None = None,
    ) -> CanonicalIntegrationConfig:
        return CanonicalIntegrationConfig(
            implementation=implementation,
            resolved_identity=resolved_identity,
            options=dict(options or {}),
            option_scopes={key: "artifact" for key in dict(options or {})},
        )

    def create_store(
        self,
        workflow_name: str,
        state_dir: Path,
        project_root: Path,
        options: dict[str, Any] | None = None,
    ) -> None:
        del workflow_name, state_dir, project_root, options
        type(self).create_store_calls += 1
        raise AssertionError("workspace real run must fail before store allocation")

    def create_terminal_history_reader(
        self,
        state_dir: Path,
        options: dict[str, Any] | None = None,
    ) -> UnavailableTerminalHistoryReader:
        del state_dir, options
        return UnavailableTerminalHistoryReader()


class UnavailableTerminalHistoryReader:
    def read_terminal_result(
        self,
        raw_path: str,
        source_root: Path,
    ) -> TerminalHistoryRead:
        del raw_path, source_root
        return TerminalHistoryRead(matched=False)


async def run_workspace_enabled_mock_e2e(
    tmp_path: Path,
    workspace_git: IsolatedGit,
) -> None:
    project_root = workspace_project(tmp_path, workspace_git)
    lesson = project_root / ".crewplane/memory/MEMORY.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text("## Existing lesson\n\nRetain this tracked Markdown.\n")
    workspace_git.run_text(project_root, "add", "-f", ".crewplane/memory/MEMORY.md")
    workspace_git.run_text(
        project_root, "commit", "-m", "Track existing project memory"
    )
    fixtures_dir = tmp_path / "fixtures"
    cache_root = tmp_path / "workspace-cache"
    config = workspace_config(cache_root, fixtures_dir)
    workflow = _workspace_workflow()
    resumed_run: Path | None = None
    with pytest.MonkeyPatch.context() as process_state:
        process_state.chdir(project_root)
        write_initial_failure_fixtures(fixtures_dir)
        first_stream = io.StringIO()
        with pytest.raises(RuntimeError, match="valid canonical candidate"):
            await run_workspace_workflow(workflow, config, Console(file=first_stream))

        write_success_fixtures(fixtures_dir)
        second_stream = io.StringIO()
        await run_workspace_workflow(workflow, config, Console(file=second_stream))
        assert "Resuming workflow" in second_stream.getvalue()
        resumed_run = resumed_succeeded_run(project_root)

        run_count_after_resume = len(run_dirs(project_root))
        duplicate_stream = io.StringIO()
        await run_workspace_workflow(workflow, config, Console(file=duplicate_stream))
        assert len(run_dirs(project_root)) == run_count_after_resume
        assert "Identical context detected" in duplicate_stream.getvalue()

        force_stream = io.StringIO()
        await run_workspace_workflow(
            workflow, config, Console(file=force_stream), force=True
        )
        assert len(run_dirs(project_root)) == run_count_after_resume + 1

    assert resumed_run is not None
    assert_workspace_e2e_artifacts(resumed_run, workspace_git)
    assert_cleanup_dry_run(project_root, cache_root)


async def run_workspace_real_run_rejects_non_filesystem_artifacts(
    tmp_path: Path,
    workspace_git: IsolatedGit,
) -> None:
    project_root = workspace_project(tmp_path, workspace_git)
    fixtures_dir = tmp_path / "fixtures"
    cache_root = tmp_path / "workspace-cache"
    config = workspace_config(
        cache_root,
        fixtures_dir,
        artifact_implementation=(
            "tests.helpers.workspace_workflow_runner:"
            "WorkspaceUnavailableArtifactsAdapter"
        ),
    )
    workflow = _workspace_workflow()
    with pytest.MonkeyPatch.context() as process_state:
        process_state.chdir(project_root)
        process_state.setattr(
            WorkspaceUnavailableArtifactsAdapter,
            "create_store_calls",
            0,
        )
        with pytest.raises(RuntimeError, match="filesystem artifacts backend"):
            await run_workspace_workflow(workflow, config, Console(file=io.StringIO()))
        assert WorkspaceUnavailableArtifactsAdapter.create_store_calls == 0


def workspace_project(tmp_path: Path, workspace_git: IsolatedGit) -> Path:
    project_root = tmp_path / "project"
    (project_root / "docs").mkdir(parents=True)
    (project_root / "src").mkdir()
    (project_root / "docs" / "input.md").write_text(
        "workspace requirements\n",
        encoding="utf-8",
    )
    (project_root / "src" / "app.txt").write_text(BASE_APP_TEXT, encoding="utf-8")
    (project_root / "workflow.task.md").write_text(
        "workspace workflow source\n",
        encoding="utf-8",
    )
    workspace_git.run_text(project_root, "init")
    workspace_git.run_text(project_root, "config", "user.name", "Crewplane Test")
    workspace_git.run_text(
        project_root,
        "config",
        "user.email",
        "crewplane-test@example.invalid",
    )
    workspace_git.run_text(
        project_root,
        "add",
        "docs/input.md",
        "src/app.txt",
        "workflow.task.md",
    )
    workspace_git.run_text(project_root, "commit", "-m", "initial")
    return project_root


def workspace_config(
    cache_root: Path,
    fixtures_dir: Path,
    artifact_implementation: str = "filesystem",
) -> Config:
    return Config(
        version=SCHEMA_VERSION,
        agents={"alpha": AgentConfig(cli_cmd=["mock"], default_model="model-a")},
        settings=Settings(
            workspace={
                "enabled": True,
                "cache_root": cache_root.as_posix(),
                "cleanup_on_success": False,
            },
            integrations={
                "invoker": {
                    "implementation": "mock",
                    "options": {
                        "observation_delay_seconds": 0,
                        "output_mode": "file",
                        "output_dir": fixtures_dir.as_posix(),
                        "strict_file_mode": True,
                    },
                },
                "ui": {"implementation": "none", "options": {}},
                "artifacts": {
                    "implementation": artifact_implementation,
                    "options": {
                        "log_cli_output": True,
                    },
                },
            },
        ),
    )


def _workspace_workflow() -> WorkflowPlan:
    return WorkflowPlan(
        name="WorkspaceMockE2E",
        worktrees={
            "scratch": {"kind": "snapshot"},
            "implementation": {"kind": "worktree"},
        },
        nodes=[
            WorkflowNode(
                id="requirements",
                mode="input",
                source="{{file:docs/input.md}}",
            ),
            WorkflowNode(
                id="snapshot.read",
                mode="sequential",
                needs=["requirements"],
                worktree="scratch",
                providers=[ProviderSpec(provider="alpha", role=ProviderRole.EXECUTOR)],
                prompt_segments=[
                    PromptSegment(
                        role="shared",
                        content=(
                            "Read requirements.\n"
                            "{{requirements.output}}\n"
                            "{{file:src/app.txt}}"
                        ),
                    )
                ],
            ),
            WorkflowNode(
                id="implement.review",
                mode="sequential",
                needs=["snapshot.read"],
                worktree="implementation",
                providers=[
                    ProviderSpec(provider="alpha", role=ProviderRole.EXECUTOR),
                    ProviderSpec(provider="alpha", role=ProviderRole.REVIEWER),
                ],
                prompt_segments=[
                    PromptSegment(
                        role="shared",
                        content=(
                            "Implement the change.\n"
                            "{{snapshot.read.output}}\n"
                            "{{file:src/app.txt}}"
                        ),
                    )
                ],
            ),
            WorkflowNode(
                id="lineage.consumer",
                mode="sequential",
                needs=["implement.review"],
                worktree="implementation",
                providers=[ProviderSpec(provider="alpha", role=ProviderRole.EXECUTOR)],
                prompt_segments=[
                    PromptSegment(
                        role="shared",
                        content=(
                            "Consume mutable lineage.\n"
                            "{{implement.review.output}}\n"
                            "{{file:src/app.txt}}"
                        ),
                    )
                ],
            ),
        ],
    )


async def run_workspace_workflow(
    workflow: WorkflowPlan,
    config: Config,
    console: Console,
    force: bool = False,
) -> None:
    await execute_workflow_run(
        config=config,
        source=PreflightWorkflowSource.from_workflow(
            workflow,
            workflow_content="workspace workflow source\n",
            composed_workflow=workflow_payload_dict(workflow),
            root_workflow_path=Path.cwd() / "workflow.task.md",
        ),
        force=force,
        no_live=True,
        console=console,
    )
