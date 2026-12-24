import json
from dataclasses import replace
from pathlib import Path

import pytest

from crewplane.artifacts.manager import OutputManager
from crewplane.artifacts.memory.selections import (
    MEMORY_PARENT_ARTIFACT_MAX_BYTES,
    memory_selection_receipt,
    validate_historical_memory_selection,
    validate_memory_selection_receipt,
)
from crewplane.cli.run.preflight import materialize_preflight_success
from crewplane.core.preflight.serialization import pretty_sorted_json_bytes
from tests.helpers.memory import compatible_lesson
from tests.helpers.platforms import symlink_or_skip
from tests.helpers.project_memory import (
    compile_memory_workflow,
    markdown_memory,
    memory_workflow,
)


@pytest.mark.parametrize(
    "body",
    [
        None,
        "Use verified bytes.",
        "Use [verified bytes][proof].\n\n[proof]: guide.md",
    ],
    ids=["unmatched", "plain", "reference-definition"],
)
def test_materialization_publishes_receipt_even_without_matching_memory(
    tmp_path: Path, body: str | None
) -> None:
    snapshot = (
        markdown_memory(compatible_lesson(title="Protected reads", body=body))
        if body is not None
        else markdown_memory()
    )
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow("protected reads " + "é" * 4094 + '\\"\n🌱'),
        snapshot,
    )
    output = OutputManager("memory", tmp_path / ".crewplane")
    plan = materialize_preflight_success(output, preview, tmp_path)
    assert (output.stages_dir / "preflight/execution-plan.json").read_bytes() == (
        pretty_sorted_json_bytes(plan)
    )
    selected = preview.memory_selections[0].selected
    if body is not None:
        (section,) = selected
        assert ("[proof]" in section.content) == ("[proof]" in body)
    else:
        assert not selected
    receipt = output.stages_dir / "preflight/memory-selection.json"
    assert receipt.is_file()
    assert json.loads(receipt.read_text())["selections"][0]["selected"] == [
        item.model_dump(mode="json") for item in preview.memory_selections[0].selected
    ]
    validate_memory_selection_receipt(plan, output.stages_dir)
    validate_historical_memory_selection(plan, output.stages_dir)


@pytest.mark.parametrize("enabled", [True, False])
def test_extraction_plan_size_limit_applies_only_to_memory_runs(
    tmp_path, monkeypatch, enabled
):
    workflow = memory_workflow("recall")
    workflow.nodes[0].memory = enabled
    preview = compile_memory_workflow(tmp_path, workflow, markdown_memory())
    output = OutputManager("memory", tmp_path / ".crewplane")
    monkeypatch.setattr(
        "crewplane.artifacts.memory.selections.MEMORY_PARENT_ARTIFACT_MAX_BYTES", 1024
    )
    path = output.stages_dir / "preflight/execution-plan.json"
    if enabled:
        with pytest.raises(
            ValueError, match="1024-byte limit for retained execution plans"
        ):
            materialize_preflight_success(output, preview, tmp_path)
        assert not path.exists()
    else:
        materialize_preflight_success(output, preview, tmp_path)
        assert path.stat().st_size > 1024


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "signature",
        "completion",
        "invalid-type",
        "selection",
        "extra",
        "symlink",
        "plan",
        "oversized_plan",
    ],
)
def test_receipt_and_historical_plan_disagreement_is_explicit(
    tmp_path: Path, damage: str
) -> None:
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow("protected reads"),
        markdown_memory(
            compatible_lesson(title="Protected reads", body="Use verified bytes.")
        ),
    )
    output = OutputManager("memory", tmp_path / ".crewplane")
    plan = materialize_preflight_success(output, preview, tmp_path)
    receipt = output.stages_dir / "preflight/memory-selection.json"
    payload = json.loads(receipt.read_text())
    if damage == "missing":
        receipt.unlink()
    elif damage == "symlink":
        outside = tmp_path / "receipt.json"
        outside.write_bytes(receipt.read_bytes())
        receipt.unlink()
        symlink_or_skip(receipt, outside)
    elif damage == "oversized_plan":
        path = output.stages_dir / "preflight/execution-plan.json"
        path.write_bytes(
            path.read_bytes().ljust(MEMORY_PARENT_ARTIFACT_MAX_BYTES + 1, b" ")
        )
        with pytest.raises(
            ValueError, match=f"{MEMORY_PARENT_ARTIFACT_MAX_BYTES}-byte read limit"
        ):
            validate_historical_memory_selection(plan, output.stages_dir)
        return
    elif damage == "plan":
        path = output.stages_dir / "preflight/execution-plan.json"
        data = json.loads(path.read_text())
        data["memory_selections"][0]["diagnostic"] = "altered"
        path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    else:
        if damage == "signature":
            payload["workflow_signature"] = "different"
        elif damage == "completion":
            payload["memory_recall_completed"] = False
        elif damage == "invalid-type":
            payload["memory_recall_completed"] = 1
        elif damage == "selection":
            payload["selections"] = []
        else:
            payload["extra"] = "unsupported"
        receipt.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
    with pytest.raises((OSError, ValueError)):
        validate_historical_memory_selection(plan, output.stages_dir)


def test_new_inspection_dates_do_not_prevent_valid_historical_reuse(
    tmp_path: Path,
) -> None:
    snapshot = markdown_memory(
        compatible_lesson(title="Protected reads", body="Use verified bytes.")
    )
    first = compile_memory_workflow(
        tmp_path, memory_workflow("protected reads"), snapshot
    )
    output = OutputManager("memory", tmp_path / ".crewplane")
    plan = materialize_preflight_success(output, first, tmp_path)
    changed = replace(snapshot, diagnostic="The derived index was unavailable.")
    current = compile_memory_workflow(
        tmp_path, memory_workflow("protected reads"), changed
    )
    current_plan = plan.model_copy(
        update={"memory_selections": current.memory_selections}
    )
    assert current_plan.memory_selections != plan.memory_selections
    validate_historical_memory_selection(current_plan, output.stages_dir)


@pytest.mark.parametrize("damage", ["duplicate_append", "empty_retained_append"])
def test_historical_reuse_rejects_recall_outside_the_frozen_append_boundary(
    tmp_path: Path, damage: str
) -> None:
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow("protected reads"),
        markdown_memory(
            compatible_lesson(title="Protected reads", body="Use verified bytes.")
        ),
    )
    output = OutputManager("memory", tmp_path / ".crewplane")
    plan = materialize_preflight_success(output, preview, tmp_path)
    path = output.stages_dir / "preflight/execution-plan.json"
    payload = json.loads(path.read_text())
    fragments = payload["render_plans"][0]["streams"][0]["fragments"]
    if damage == "duplicate_append":
        fragments.append({**fragments[-1], "fragment_index": len(fragments)})
    else:
        selection = plan.memory_selections[0].model_copy(
            update={"selected": (), "rendered": "", "rendered_chars": 0}
        )
        plan = plan.model_copy(update={"memory_selections": [selection]})
        payload["memory_selections"] = [selection.model_dump(mode="json")]
        receipt = output.stages_dir / "preflight/memory-selection.json"
        receipt.write_text(
            json.dumps(memory_selection_receipt(plan)),
            encoding="utf-8",
            newline="\n",
        )
    path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")

    with pytest.raises(ValueError, match="[Mm]emory"):
        validate_historical_memory_selection(plan, output.stages_dir)
