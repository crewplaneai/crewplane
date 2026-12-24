from dataclasses import replace
from pathlib import Path

import pytest

from crewplane.core.preflight.models import PreflightExecutionPlan
from tests.helpers.memory import compatible_lesson
from tests.helpers.project_memory import (
    compile_memory_workflow,
    markdown_memory,
    memory_config,
    memory_plan,
    memory_workflow,
)


def test_edits_and_removals_change_new_plans_and_preserve_frozen_text(tmp_path):
    workflow = memory_workflow("protected reads")

    def plan_for(*bodies):
        return compile_memory_workflow(
            tmp_path,
            workflow,
            markdown_memory(
                *(
                    compatible_lesson(title="Protected reads", body=body)
                    for body in bodies
                )
            ),
        )

    original = plan_for("Keep the initial check.")
    edited = plan_for("Keep the stronger check.")
    removed = plan_for()
    assert len({p.workflow_signature for p in (original, edited, removed)}) == 3
    assert (
        "Keep the initial check."
        in memory_plan(original, tmp_path).render_plans[0].streams[0].fragments[-1].text
    )
    assert "Keep the stronger check." in edited.memory_selections[0].rendered
    assert not removed.memory_selections[0].rendered


def test_extractor_timeout_and_cache_diagnostics_do_not_change_identity(tmp_path):
    memory = markdown_memory(
        compatible_lesson(title="Protected reads", body="Use verified bytes.")
    )
    workflow = memory_workflow("protected reads")
    config = memory_config()
    initial = compile_memory_workflow(tmp_path, workflow, memory, config)
    config.settings.memory.extractor = "beta"
    config.settings.memory.extraction_timeout_seconds = 333
    second = compile_memory_workflow(
        tmp_path, workflow, replace(memory, diagnostic="rebuilt index"), config
    )
    assert initial.memory_selections != second.memory_selections
    assert initial.workflow_signature == second.workflow_signature


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "incomplete",
        "duplicate",
        "owner",
        "role",
        "optout",
        "text",
        "fragment_role",
        "fragment_index",
        "duplicate_append",
        "empty_retained_append",
        "append_boundary",
        "missing_append_boundary",
        "identity",
        "limit",
        "rendered_size",
        "query",
    ],
)
def test_plan_rejects_tampered_frozen_selection_contract(
    tmp_path: Path, damage: str
) -> None:
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow("protected reads"),
        markdown_memory(
            compatible_lesson(title="Protected reads", body="Use verified bytes.")
        ),
    )
    payload = memory_plan(preview, tmp_path).model_dump(mode="json")
    selection = payload["memory_selections"][0]
    fragment = payload["render_plans"][0]["streams"][0]["fragments"][-1]
    if damage == "missing":
        payload["memory_selections"] = []
    elif damage == "incomplete":
        payload["memory_recall_completed"] = False
    elif damage == "duplicate":
        payload["memory_selections"].append(selection)
    elif damage == "owner":
        selection["node_id"] = "missing"
    elif damage == "role":
        selection["role"] = "reviewer"
    elif damage == "optout":
        payload["nodes"][0]["memory"] = False
    elif damage == "text":
        fragment["text"] += "changed"
    elif damage == "fragment_role":
        fragment["source_role"] = "executor"
    elif damage == "fragment_index":
        fragment["fragment_index"] = 17
    elif damage == "duplicate_append":
        fragments = payload["render_plans"][0]["streams"][0]["fragments"]
        fragments.append({**fragment, "fragment_index": len(fragments)})
    elif damage == "empty_retained_append":
        selection.update(selected=[], rendered="", rendered_chars=0)
    elif damage == "append_boundary":
        selection["append_after_fragment_count"] += 1
    elif damage == "missing_append_boundary":
        del selection["append_after_fragment_count"]
    elif damage == "identity":
        selection["selected"][0]["markdown"] += "forged"
    elif damage == "limit":
        selection["max_chars"] = 1
    elif damage == "rendered_size":
        selection["ranks"] = []
    elif damage == "query":
        selection["query"]["terms"].append("fabricated")
    with pytest.raises(ValueError, match="[Mm]emory|[Ss]election|[Qq]uery"):
        PreflightExecutionPlan.model_validate(payload)


@pytest.mark.parametrize("setting,value", [("max_records", 1), ("max_chars", 1)])
def test_effective_recall_limits_change_identity_and_no_fit_remains_recorded(
    tmp_path: Path, setting: str, value: int
) -> None:
    config = memory_config()
    snapshot = markdown_memory(
        compatible_lesson(title="Protected reads", body="Use verified bytes.")
    )
    initial = compile_memory_workflow(
        tmp_path, memory_workflow("protected reads"), snapshot, config
    )
    setattr(config.settings.memory, setting, value)
    changed = compile_memory_workflow(
        tmp_path, memory_workflow("protected reads"), snapshot, config
    )
    assert changed.workflow_signature != initial.workflow_signature
    if setting == "max_chars":
        assert not changed.memory_selections[0].rendered
        assert changed.memory_selections[0].budget_exclusions


def test_unrelated_markdown_is_unsigned(tmp_path):
    original = compatible_lesson(title="Protected reads", body="Use verified bytes.")
    workflow = memory_workflow("protected reads")
    first = compile_memory_workflow(tmp_path, workflow, markdown_memory(original))
    second = compile_memory_workflow(
        tmp_path,
        workflow,
        markdown_memory(
            original, compatible_lesson(title="Quantum optics", body="Photon.")
        ),
    )
    assert (
        first.memory_selections[0].snapshot_id
        != second.memory_selections[0].snapshot_id
    )
    assert first.workflow_signature == second.workflow_signature


def test_extractor_adapter_registration_remains_part_of_parent_identity(
    tmp_path: Path,
) -> None:
    config = memory_config()
    snapshot = markdown_memory(
        compatible_lesson(title="Protected reads", body="Use verified bytes.")
    )
    task = memory_workflow("protected reads")
    initial = compile_memory_workflow(tmp_path, task, snapshot, config)
    config.settings.integrations.invoker.options["observation_delay_seconds"] = 0.1
    changed = compile_memory_workflow(tmp_path, task, snapshot, config)
    assert changed.workflow_signature != initial.workflow_signature


def test_equivalent_effective_memory_defaults_have_the_same_identity(
    tmp_path: Path,
) -> None:
    snapshot = markdown_memory(
        compatible_lesson(title="Protected reads", body="Use verified bytes.")
    )
    inherited = memory_workflow("protected reads")
    explicit = inherited.model_copy(deep=True)
    explicit.memory = False
    explicit.nodes[0].memory = True
    first = compile_memory_workflow(tmp_path, inherited, snapshot)
    second = compile_memory_workflow(tmp_path, explicit, snapshot)
    assert first.workflow_signature == second.workflow_signature
    config = memory_config()
    config.settings.memory.enabled = False
    disabled_project = compile_memory_workflow(tmp_path, explicit, None, config)
    assert disabled_project.workflow_signature != first.workflow_signature
    inherited.memory = False
    explicit.nodes[0].memory = False
    first_disabled = compile_memory_workflow(tmp_path, inherited, None)
    second_disabled = compile_memory_workflow(tmp_path, explicit, None)
    assert first_disabled.workflow_signature == second_disabled.workflow_signature
    assert first_disabled.workflow_signature == disabled_project.workflow_signature
    assert first_disabled.memory_selections == second_disabled.memory_selections == []
