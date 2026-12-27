import asyncio

import pytest

from crewplane.architecture.contracts import CommandResult
from crewplane.bootstrap import build_runtime_components, build_runtime_config_snapshot
from crewplane.core.config import AgentConfig
from tests.helpers.cli_provider import provider_config, provider_source, quiet_console
from tests.helpers.observability import topology_from_workflow


@pytest.mark.usefixtures("posix_cli_plans")
def test_builtin_antigravity_binds_to_a_custom_agent(tmp_path, monkeypatch):
    agent = AgentConfig(cli_cmd=["agy"], provider_kind="antigravity")
    config = provider_config(agent, {})
    snapshot = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    )
    assert snapshot.invoker_options == {"providers": {}}
    components = build_runtime_components(
        config=config,
        workflow_topology=topology_from_workflow(provider_source().workflow),
        state_dir=tmp_path / ".crewplane",
        project_root=tmp_path,
        console=quiet_console(),
        no_live=True,
        invoker_options=snapshot.invoker_options,
    )
    invoker = components.base_invoker
    presentation = invoker.log_presentation_for(agent)
    assert (presentation.format, presentation.profile) == ("json_lines", "generic")

    async def runner(**kwargs):
        assert kwargs["cmd"][1:3] == ["--input-format", "stream-json"]
        return CommandResult(
            0,
            '{"event":"result","result":{"status":"SUCCESS","response":"answer"}}',
            "",
        )

    monkeypatch.setattr(
        "crewplane.runtime.agent.invocation.command.run_command_once", runner
    )
    output = tmp_path / "answer.md"
    asyncio.run(invoker.invoke(agent, None, "prompt", output, tmp_path))
    assert output.read_text(encoding="utf-8") == "answer"
