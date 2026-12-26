from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console

from crewplane.bootstrap import build_runtime_config_snapshot
from crewplane.core.config import Config
from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.retrieval import fuse_candidates, select_sections
from crewplane.core.memory.sections import PreparedMemory, section_markdown
from crewplane.core.preflight import (
    PreflightCompileOptions,
    PreflightWorkflowSource,
)
from crewplane.core.preflight.compiler import capture_preflight, finalize_preflight
from crewplane.core.preflight.models import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.staging import CapturedCompilation
from crewplane.core.workflow.models import WorkflowPlan
from crewplane.version import SCHEMA_VERSION
from tests.helpers.memory import memory_bullet


def markdown_memory(*lessons: LessonProposal) -> PreparedMemory:
    sections = []
    for index, lesson in enumerate(lessons):
        authored = memory_bullet(f"{lesson.title}: {lesson.body}")
        sections.extend(section_markdown(f"lesson-{index}.md", authored.encode()))
    return PreparedMemory(
        digest_payload([s.identity for s in sections]), tuple(sections)
    )


def markdown_role(text: str, *lessons: LessonProposal):
    from crewplane.core.memory.query import QueryContribution, build_query
    from crewplane.core.memory.retrieval import RoleRetrieval

    inputs = (QueryContribution(kind="literal", source="test", text=text),)
    return RoleRetrieval(
        markdown_memory(*lessons),
        "node",
        "executor",
        build_query(inputs),
        task_inputs=inputs,
    )


def memory_config() -> Config:
    return Config.model_validate(
        {
            "version": SCHEMA_VERSION,
            "agents": {"alpha": {"cli_cmd": ["mock"]}, "beta": {"cli_cmd": ["mock"]}},
            "settings": {
                "max_concurrent_nodes": 1,
                "integrations": {"invoker": {"implementation": "mock"}},
            },
        }
    )


async def evaluate_captured_roles(
    captured: CapturedCompilation, evaluate_numerical: bool = True
) -> PreflightCompilationPreview:
    """Exercise local ranking and compilation independently of provider selection."""
    from crewplane.cli.memory.preflight import score_roles

    selections = await score_roles(
        captured.memory_roles,
        captured.options.project_root,
        captured.options.memory_cache_writable,
        captured.options.memory_deadline,
        evaluate_numerical=evaluate_numerical,
    )
    return finalize_preflight(captured, selections)


def compile_memory_workflow(
    root: Path,
    workflow: WorkflowPlan | PreflightWorkflowSource,
    memory: PreparedMemory | None,
    config: Config | None = None,
    variables: dict[str, str] | None = None,
) -> PreflightCompilationPreview:
    config = config or memory_config()
    runtime = build_runtime_config_snapshot(
        config, Console(), no_live=True, project_root=root
    ).snapshot
    source = (
        workflow
        if isinstance(workflow, PreflightWorkflowSource)
        else PreflightWorkflowSource.from_workflow(workflow)
    )
    captured = capture_preflight(
        source,
        config,
        runtime,
        PreflightCompileOptions(
            root,
            root / ".crewplane",
            memory_snapshot=memory,
            runtime_variables=variables or {},
            environment={"TOKEN": "secret-context"},
        ),
    )

    if isinstance(captured, PreflightCompilationPreview):
        return captured
    selections = []
    corpus = LexicalCorpus(memory.sections if memory else ())
    for role in captured.memory_roles:
        ranks = (
            fuse_candidates(role, corpus.rank(role.query), ()) if role.eligible else ()
        )
        selections.append(
            select_sections(
                role,
                ranks,
                tuple(r.section_id for r in ranks),
                "lexical" if role.eligible else "none",
            )
        )
    return finalize_preflight(captured, tuple(selections))


def memory_plan(
    preview: PreflightCompilationPreview, root: Path
) -> PreflightExecutionPlan:
    return PreflightExecutionPlan.from_preview(
        preview,
        "run",
        "run",
        root.as_posix(),
        root.as_posix(),
        (root / "manifests").as_posix(),
        datetime(2026, 10, 1, tzinfo=UTC),
    )


def memory_workflow(prompt: str, review: str | None = None) -> WorkflowPlan:
    segments = [{"role": "executor" if review else "shared", "content": prompt}]
    providers = [{"provider": "alpha"}]
    if review:
        segments.append({"role": "reviewer", "content": review})
        providers.append({"provider": "beta", "role": "reviewer"})
    return WorkflowPlan.model_validate(
        {
            "name": "Recall",
            "memory": True,
            "nodes": [
                {
                    "id": "work",
                    "mode": "sequential",
                    "providers": providers,
                    "prompt_segments": segments,
                }
            ],
        }
    )
