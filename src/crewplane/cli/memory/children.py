"""Provider and workflow preparation shared by the two memory children."""

from pathlib import Path
from typing import Literal

from crewplane.adapters.invokers.cli_invoker.capabilities import cli_reasoning_default
from crewplane.cli.run.preflight import uses_cli_invoker, uses_mock_invoker
from crewplane.core.config import Config
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.workflow.markdown import parse_workflow_markdown_text
from crewplane.core.workflow.models import WorkflowPlan
from crewplane.version import SCHEMA_VERSION

type Purpose = Literal["extraction", "recall"]


def child_source(
    config: Config, extractor: str, project_root: Path, purpose: Purpose
) -> PreflightWorkflowSource:
    """Read the packaged one-node task and select the configured extractor.

    Workflow validation and resource read errors propagate before child allocation.
    """
    path = (
        Path(__file__).resolve().parents[2]
        / "resources"
        / "workflows"
        / f"memory-{purpose}.task.md"
    )
    text = path.read_text(encoding="utf-8").replace(
        "__SCHEMA_VERSION__", SCHEMA_VERSION
    )
    payload = parse_workflow_markdown_text(path, text)
    workflow = WorkflowPlan.model_validate(
        {key: value for key, value in payload.items() if key != "imports"}
    )
    provider = workflow.nodes[0].providers[0]
    provider.provider = extractor
    provider.reasoning = (
        cli_reasoning_default(
            config.agents[extractor], provider.reasoning, project_root
        )
        if uses_cli_invoker(config)
        else None
    )
    return PreflightWorkflowSource.from_workflow(
        workflow, workflow_content=text, root_workflow_path=path
    )


def child_config(config: Config, purpose: Purpose) -> Config:
    """Isolate the memory child and scope its mock fixture to this run."""
    settings = config.settings.model_copy(deep=True)
    settings.memory.enabled = False
    settings.workspace.enabled = False
    if uses_mock_invoker(config):
        settings.integrations.invoker.implementation = (
            f"crewplane.adapters.invokers.mock:Memory{purpose.title()}MockAdapter"
        )
    return config.model_copy(update={"settings": settings})
