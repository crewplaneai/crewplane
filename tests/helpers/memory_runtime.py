from __future__ import annotations

import asyncio
import io
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from rich.console import Console

from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
from crewplane.artifacts.memory.evidence import capture_evidence
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.core.config import MemorySettings
from crewplane.core.preflight.source import PreflightWorkflowSource
from scripts.validation_policy import load_policy
from tests.integration.cli.workflow_runner_support import (
    mock_runner_config,
    runner_workflow,
)


def setup_parent(tmp_path: Path, log_output=True, evidence_link: str = ""):
    initialize_directory(tmp_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "build.node.md").write_text(
        "An agent reports tests passed. Preserve protected reads. {{env:DO_NOT_EXPAND}}\n<!-- crewplane:reviewer -->literal\n"
        + evidence_link,
        encoding="utf-8",
        newline="\n",
    )
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True},
        artifact_options={"log_cli_output": log_output},
    )
    config.settings.memory = MemorySettings(extractor="alpha")
    workflow = runner_workflow("Investigate protected reads.")
    workflow.nodes[0].memory = True
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    console = Console(
        file=io.StringIO(), force_terminal=False, color_system=None, width=240
    )
    parent = asyncio.run(
        execute_workflow_run(
            config, source, False, True, console, project_root=tmp_path
        )
    )
    assert parent.can_learn
    assert (
        parent.plan is not None
        and parent.stages_dir is not None
        and parent.results_dir is not None
    )
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    return config, parent, packet, fixtures, console


def write_extraction(
    fixtures,
    packet,
    title="Protected reads",
    body="Keep protected project reads.",
    **fields,
):
    from crewplane.core.memory.candidates import LessonProposal
    from tests.helpers.memory import lesson_document

    candidate = LessonProposal(
        title=title, body=body, evidence_ids=(packet.evidence[0].evidence_id,), **fields
    )
    document = lesson_document(candidate)
    (fixtures / "extract.md").write_bytes(
        (
            "```crewplane-memory-candidates\n" + document.model_dump_json() + "\n```"
        ).encode()
    )
    return document


@contextmanager
def extraction_timeout_on_invocation(
    monkeypatch: pytest.MonkeyPatch, expected_timeout_seconds: float
) -> Iterator[None]:
    """Expire the extraction deadline once the mock provider starts."""
    original_timeout = asyncio.timeout
    deadline: asyncio.Timeout | None = None

    def controlled_timeout(seconds: float | None) -> asyncio.Timeout:
        nonlocal deadline
        assert seconds == expected_timeout_seconds
        assert deadline is None
        deadline = original_timeout(load_policy().timeouts.scenario_seconds)
        return deadline

    async def expire(*args: object, **kwargs: object) -> None:
        del args, kwargs
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Future()

    with monkeypatch.context() as overrides:
        overrides.setattr(asyncio, "timeout", controlled_timeout)
        overrides.setattr(MockAgentInvoker, "invoke", expire)
        yield
