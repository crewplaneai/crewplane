from pathlib import Path

import pytest

from crewplane.core.preflight.foreach.expansion import instantiate_foreach
from crewplane.core.preflight.foreach.reconstruction import apply_expansion
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.core.preflight.source import load_workflow_source_for_preflight
from tests.helpers.foreach import (
    copy_foreach_fixture,
    workflow_document,
    write_workflow_document,
)
from tests.helpers.memory import compatible_lesson
from tests.helpers.project_memory import (
    compile_memory_workflow,
    markdown_memory,
    memory_config,
    memory_plan,
)


@pytest.mark.parametrize(
    "items", [[], [{"file": "anchor.md"}, {"file": "checks.py"}, {"file": "anchor.md"}]]
)
def test_literal_items_freeze_separate_role_inputs_and_render_on_expansion(
    tmp_path, items
):
    path = copy_foreach_fixture(tmp_path)
    authored, body = workflow_document(path)
    authored["memory"] = True
    authored["description"] = "Maintain valid project links."
    group = next(node for node in authored["nodes"] if node["id"] == "chunks")
    group["items"] = [dict(item, settings={"api_key": "DO_NOT_SEND"}) for item in items]
    write_workflow_document(path, authored, body)
    source = load_workflow_source_for_preflight(path, tmp_path)
    snapshot = markdown_memory(
        compatible_lesson(title="Anchor", body="Keep anchor.md links unique."),
        compatible_lesson(title="Checks", body="Preserve checks.py stream recovery."),
    )
    preview = compile_memory_workflow(tmp_path, source, snapshot, memory_config())
    assert not preview.has_errors(), preview.diagnostics
    plan = memory_plan(preview, tmp_path)
    template = plan.foreach_templates[0]
    assert [item.item_index for item in template.memory_selections] == list(
        range(len(items))
    )
    for selection, item in zip(template.memory_selections, items, strict=True):
        assert item["file"] in selection.query.text
        assert "DO_NOT_SEND" not in selection.query.text
        assert item["file"] in selection.rendered
    batch = instantiate_foreach(plan, template, template.items, {})
    expanded = apply_expansion(plan, batch)
    assert (
        PreflightExecutionPlan.model_validate_json(expanded.model_dump_json())
        == expanded
    )
    for selection in batch.memory_selections:
        render = next(r for r in batch.render_plans if r.node_id == selection.node_id)
        stream = next(s for s in render.streams if s.target_role == selection.role)
        assert stream.fragments[-1].text == selection.rendered
    if items:
        swapped = [template.items[1], template.items[0], template.items[2]]
        with pytest.raises(ValueError, match="Literal expansion items differ"):
            instantiate_foreach(plan, template, swapped, {})
        damaged = expanded.model_dump(mode="json")
        next(s for s in damaged["memory_selections"] if s["item_index"] == 0)[
            "item_index"
        ] = 1
        with pytest.raises(ValueError, match="Generated memory selections"):
            PreflightExecutionPlan.model_validate(damaged)


def test_literal_items_schedule_both_roles_in_item_order(tmp_path: Path) -> None:
    path = copy_foreach_fixture(tmp_path)
    parent, body = workflow_document(path)
    parent["memory"] = True
    group = next(node for node in parent["nodes"] if node["id"] == "chunks")
    group["items"] = [{"file": "a.md"}, {"file": "b.py"}]
    write_workflow_document(path, parent, body)
    child = tmp_path / "analyze.md"
    analysis, body = workflow_document(child)
    node = next(node for node in analysis["nodes"] if node["id"] == "analyze")
    node["mode"] = "sequential"
    node["providers"].append({"provider": "beta", "role": "reviewer"})
    write_workflow_document(child, analysis, body)

    source = load_workflow_source_for_preflight(path, tmp_path)
    preview = compile_memory_workflow(tmp_path, source, markdown_memory())
    assert not preview.has_errors(), preview.diagnostics
    selections = memory_plan(preview, tmp_path).foreach_templates[0].memory_selections
    assert [(s.item_index, s.role) for s in selections] == [
        (0, "executor"),
        (0, "reviewer"),
        (1, "executor"),
        (1, "reviewer"),
    ]
    for selection in selections:
        assert group["items"][selection.item_index]["file"] in selection.query.text
        assert not selection.query.exclusions


def test_disabled_memory_overrides_foreach_and_imports_before_compilation(tmp_path):
    path = copy_foreach_fixture(tmp_path)
    for workflow in (path, path.with_name("child.md"), path.with_name("analyze.md")):
        document, body = workflow_document(workflow)
        document["memory"] = True
        write_workflow_document(workflow, document, body)

    source = load_workflow_source_for_preflight(path, tmp_path)
    config = memory_config()
    config.settings.memory.enabled = False
    preview = compile_memory_workflow(tmp_path, source, None, config)
    assert not preview.has_errors(), preview.diagnostics
    assert preview.default_memory_extractor is None
    assert not preview.memory_selections
    assert not any(node.memory for node in preview.nodes)
    (template,) = preview.foreach_templates
    assert not template.memory_selections
    assert not any(node.memory for node in template.nodes)

    disabled = load_workflow_source_for_preflight(path, tmp_path, memory_enabled=False)
    assert not disabled.uses_memory
    assert all(not node.get("memory") for node in disabled.composed_workflow["nodes"])
    assert source.uses_memory


def test_recall_keeps_distinct_literal_items_beyond_the_search_prefix(tmp_path):
    import json
    from unittest.mock import Mock

    from rich.console import Console

    from crewplane.bootstrap import build_runtime_config_snapshot
    from crewplane.core.memory.policy import MAX_QUERY_CHARS
    from crewplane.core.memory.recall import recall_request
    from crewplane.core.preflight import PreflightCompileOptions
    from crewplane.core.preflight.compiler import capture_preflight

    path = copy_foreach_fixture(tmp_path)
    authored, body = workflow_document(path)
    authored["memory"] = True
    group = next(node for node in authored["nodes"] if node["id"] == "chunks")
    details = "x" * MAX_QUERY_CHARS
    items = [{"details": details, "file": name} for name in ("a.md", "b.py")]
    group["items"] = [dict(item, api_key="HIDDEN") for item in items]
    write_workflow_document(path, authored, body)
    config = memory_config()
    captured = capture_preflight(
        load_workflow_source_for_preflight(path, tmp_path),
        config,
        build_runtime_config_snapshot(
            config, Console(), no_live=True, project_root=tmp_path
        ).snapshot,
        PreflightCompileOptions(
            tmp_path,
            tmp_path / ".crewplane",
            memory_snapshot=markdown_memory(
                compatible_lesson(title="Links", body="Check anchors.")
            ),
        ),
    )
    roles = tuple(role for role in captured.memory_roles if role.item_index is not None)
    assert len(roles) == 2
    assert all(role.query.examined_chars <= MAX_QUERY_CHARS for role in roles)
    variables = recall_request(roles, Mock()).variables()
    assert "HIDDEN" not in variables["memory_tasks"]
    data = json.loads(variables["memory_tasks"])
    for target in data["targets"]:
        inputs = [data["inputs"][i] for i in target["inputs"]]
        (item,) = [i for i in inputs if i["kind"] == "item"]
        assert json.loads(item["text"]) == items[target["item_index"]]


def test_foreach_freezes_recall_once_and_only_remaps_selection_ownership(
    tmp_path: Path,
) -> None:
    path = copy_foreach_fixture(tmp_path)
    authored, body = workflow_document(path)
    authored["memory"] = True
    write_workflow_document(path, authored, body)
    source = load_workflow_source_for_preflight(path, tmp_path)
    snapshot = markdown_memory(
        compatible_lesson(
            title="Review chunks", body="Review the captured chunk bytes."
        )
    )
    config = memory_config()
    preview = compile_memory_workflow(tmp_path, source, snapshot, config)
    assert not preview.has_errors(), preview.diagnostics
    plan = memory_plan(preview, tmp_path)
    template = plan.foreach_templates[0]
    assert template.memory_selections
    assert all(
        selection.node_id.startswith("chunks.template.")
        for selection in template.memory_selections
    )
    assert all(
        selection.append_after_fragment_count > 0
        for selection in template.memory_selections
    )
    assert all(
        "at most 4 items" not in str(selection.query.contributions).lower()
        for selection in preview.memory_selections
    )
    assert any(
        "runtime collection item" in exclusion.reason
        for selection in template.memory_selections
        for exclusion in selection.query.exclusions
    )

    batch = instantiate_foreach(
        plan, template, [{"keyword": "unseen-one"}, {"keyword": "unseen-two"}], {}
    )
    expanded = apply_expansion(plan, batch)
    for selection in batch.memory_selections:
        ordinal = 0 if ".i0." in selection.node_id else 1
        original_id = selection.node_id.replace(f".i{ordinal}.", ".template.", 1)
        original = next(
            item
            for item in template.memory_selections
            if item.node_id == original_id and item.role == selection.role
        )
        assert selection.model_copy(update={"node_id": original_id}) == original
        assert "unseen" not in str(selection.query.model_dump())
    assert len(expanded.memory_selections) == len(plan.memory_selections) + len(
        batch.memory_selections
    )
    assert (
        PreflightExecutionPlan.model_validate_json(expanded.model_dump_json())
        == expanded
    )

    damaged = expanded.model_dump(mode="json")
    generated = next(
        selection
        for selection in damaged["memory_selections"]
        if ".i0." in selection["node_id"]
    )
    generated["diagnostic"] = "tampered frozen inspection"
    with pytest.raises(ValueError, match="Generated memory selections"):
        PreflightExecutionPlan.model_validate(damaged)

    damaged = expanded.model_dump(mode="json")
    selected = next(
        selection
        for selection in damaged["memory_selections"]
        if ".i0." in selection["node_id"] and selection["rendered"]
    )
    render = next(
        render
        for render in damaged["render_plans"]
        if render["node_id"] == selected["node_id"]
    )
    stream = next(
        stream
        for stream in render["streams"]
        if stream["target_role"] == selected["role"]
    )
    stream["fragments"].append(
        {
            **stream["fragments"][-1],
            "fragment_index": len(stream["fragments"]),
        }
    )
    with pytest.raises(ValueError, match="[Mm]emory.*append boundary"):
        PreflightExecutionPlan.model_validate(damaged)
