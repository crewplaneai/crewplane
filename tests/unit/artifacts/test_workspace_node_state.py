from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from crewplane.artifacts.manager import OutputManager
from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
from crewplane.artifacts.memory.outputs import retain_memory_outputs
from crewplane.artifacts.naming import build_node_state_filename
from crewplane.artifacts.workspace.node_state import (
    WorkspaceDescriptorLookup,
    build_node_workspace_descriptor,
    refresh_node_workspace_descriptor,
)
from crewplane.core.execution_state import NodeState
from crewplane.core.preflight.workspace.observability import node_workspace_descriptor
from crewplane.version import SCHEMA_VERSION
from tests.helpers.artifacts import node_artifact_request
from tests.helpers.platforms import requires_workspace_support, symlink_or_skip
from tests.helpers.resume import (
    WORKTREE_CONTRACT_PAYLOAD,
    make_node_state,
    make_plan,
    make_run_manifest,
    make_workspace_source_snapshot,
    write_result,
)
from tests.helpers.workspace_branch_export import record_node_branch_export
from tests.helpers.workspace_records import workspace_selection_record

pytestmark = requires_workspace_support


@pytest.mark.parametrize("kind", ["snapshot", "worktree"])
@pytest.mark.parametrize("source_kind", ["project", "node"])
def test_policy_fields_preserve_serialized_descriptors(
    tmp_path: Path, kind: str, source_kind: str
) -> None:
    plan = _workspace_plan()
    source_node_id = "upstream" if source_kind == "node" else None
    policy = workspace_selection_record(
        kind=kind, source_kind=source_kind, source_node_id=source_node_id
    )
    node = plan.nodes[0].model_copy(update={"workspace_policy": policy})
    output = OutputManager("Workflow", base_dir=tmp_path)
    stage_dir = output.create_node_dir(node_artifact_request(node.id))
    (stage_dir / "workspace-state.json").write_text("{}", encoding="utf-8")
    expected = {
        "logical_worktree_name": "primary",
        "kind": kind,
        "source_kind": source_kind,
        "source_node_id": source_node_id,
        "clean_start": "strict",
        "materialization": f"{kind}_checkout",
        "lineage_producer": kind == "worktree",
        "writable": True,
    }

    persisted = build_node_workspace_descriptor(node, plan, output)
    visible = node_workspace_descriptor(node, plan.workspace_file_locators)

    for descriptor in (persisted, visible):
        assert descriptor is not None
        serialized = json.loads(json.dumps(descriptor))
        assert {key: serialized[key] for key in expected} == expected
        keys = list(serialized)
        first = keys.index("logical_worktree_name")
        assert keys[first : first + len(expected)] == list(expected)
    assert persisted is not None
    assert persisted["policy"] == policy.model_dump(mode="json", exclude_none=True)
    assert len(persisted["states"]) == 1
    assert visible["setup_profile"] is None
    lookup = WorkspaceDescriptorLookup(output.stages_dir, node.id, stage_dir)
    assert build_node_workspace_descriptor(node, plan, lookup) == persisted


def test_build_node_workspace_descriptor_records_state_and_bundle_artifacts(
    tmp_path: Path,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    stage_dir = output.create_node_dir(node_artifact_request("a"))
    bundle_payload = b"bundle"
    bundle_path = stage_dir / "workspace-bundles" / "a.bundle"
    bundle_path.parent.mkdir(parents=True)
    bundle_path.write_bytes(bundle_payload)
    setup_path = stage_dir / "workspace-setup" / "setup.json"
    setup_path.parent.mkdir()
    setup_path.write_bytes(b"{}\n")
    payload = _workspace_state_payload(plan, bundle_payload)
    payload["setup"] = {"metadata_path": "workspace-setup/setup.json"}
    state_path = stage_dir / "workspace-state.json"
    state_path.write_text(
        json.dumps(payload, sort_keys=True),
        encoding="utf-8",
    )

    descriptor = build_node_workspace_descriptor(plan.nodes[0], plan, output)

    lookup = WorkspaceDescriptorLookup(output.stages_dir, "a", stage_dir)
    assert build_node_workspace_descriptor(plan.nodes[0], plan, lookup) == descriptor
    assert descriptor is not None
    assert descriptor["enabled"] is True
    assert descriptor["worktree_contract"] == WORKTREE_CONTRACT_PAYLOAD
    assert descriptor["lineage_producer"] is True
    assert descriptor["invoker"]["launch_mode"] == "mock_no_child_process"
    states = descriptor["states"]
    assert isinstance(states, list)
    assert len(states) == 1
    state = states[0]
    assert isinstance(state, dict)
    artifact = state["workspace_state_artifact"]
    assert artifact["relative_path"] == "a/workspace-state.json"
    assert artifact["size_bytes"] == state_path.stat().st_size
    assert isinstance(artifact["resume_sha256"], str)
    assert isinstance(artifact["resume_size_bytes"], int)
    assert state["invocation_source"]["source_kind"] == "project"
    assert state["invoker"]["launch_mode"] == "mock_no_child_process"
    assert state["workspace"]["effective_cwd"] is None
    assert state["execution"]["workspace_path"] == "/tmp/workspace-a"
    assert state["child_process_environment"]["applied"] is False
    assert state["result"]["result_tree"] == "d" * 40
    assert state["rendered_workspace_files"][0]["invocation_id"] == "a.alpha"
    bundle = state["bundle"]
    assert bundle["sha256"] == hashlib.sha256(bundle_payload).hexdigest()
    assert bundle["artifact"] == {
        "relative_path": "a/workspace-bundles/a.bundle",
        "sha256": hashlib.sha256(bundle_payload).hexdigest(),
        "size_bytes": len(bundle_payload),
    }
    assert state["setup"] == {
        "metadata_path": "workspace-setup/setup.json",
        "metadata_artifact": {
            "relative_path": "a/workspace-setup/setup.json",
            "sha256": hashlib.sha256(b"{}\n").hexdigest(),
            "size_bytes": 3,
        },
    }


@pytest.mark.parametrize("kind", ["bundle", "setup"])
@pytest.mark.parametrize("failure", ["missing", "permission"])
def test_workspace_descriptor_artifact_failure_contract(
    tmp_path, monkeypatch, kind, failure
):
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    stage_dir = output.create_node_dir(node_artifact_request("a"))
    payload = _workspace_state_payload(plan, b"bundle")
    if kind == "bundle":
        relative_path = "a/workspace-bundles/a.bundle"
        artifact_path = output.stages_dir / relative_path
    else:
        payload.pop("bundle")
        relative_path = "workspace-setup/setup.json"
        payload["setup"] = {"metadata_path": relative_path}
        artifact_path = stage_dir / relative_path
    state_path = stage_dir / "workspace-state.json"
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    before = state_path.read_bytes()
    denied = PermissionError("artifact denied")
    original_lstat = Path.lstat

    def lstat(path):
        if path == artifact_path:
            raise denied
        return original_lstat(path)

    if failure == "permission":
        artifact_path.parent.mkdir(parents=True)
        artifact_path.write_bytes(b"artifact")
        monkeypatch.setattr(Path, "lstat", lstat)
        with pytest.raises(PermissionError) as caught:
            build_node_workspace_descriptor(plan.nodes[0], plan, output)
        assert caught.value is denied
    else:
        with pytest.raises(RuntimeError) as caught:
            build_node_workspace_descriptor(plan.nodes[0], plan, output)
        assert (
            str(caught.value)
            == f"Workspace {kind} artifact is missing: {relative_path}"
        )
    assert state_path.read_bytes() == before


def test_build_node_workspace_descriptor_requires_workspace_state(
    tmp_path: Path,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    output.create_node_dir(node_artifact_request("a"))

    with pytest.raises(RuntimeError, match="no workspace-state artifact"):
        build_node_workspace_descriptor(plan.nodes[0], plan, output)


def test_build_node_workspace_descriptor_rejects_hardlinked_bundle(
    tmp_path: Path,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    stage_dir = output.create_node_dir(node_artifact_request("a"))
    outside_bundle = tmp_path / "outside.bundle"
    bundle_payload = b"bundle"
    outside_bundle.write_bytes(bundle_payload)
    bundle_path = stage_dir / "workspace-bundles" / "a.bundle"
    bundle_path.parent.mkdir(parents=True)
    try:
        os.link(outside_bundle, bundle_path)
    except OSError:
        pytest.skip("hardlink creation is unavailable")
    state_path = stage_dir / "workspace-state.json"
    state_path.write_text(
        json.dumps(_workspace_state_payload(plan, bundle_payload), sort_keys=True),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="Workspace bundle artifact is missing"):
        build_node_workspace_descriptor(plan.nodes[0], plan, output)


def test_build_node_workspace_descriptor_rejects_symlinked_setup_parent(
    tmp_path: Path,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    stage_dir = output.create_node_dir(node_artifact_request("a"))
    bundle_payload = b"bundle"
    bundle_path = stage_dir / "workspace-bundles" / "a.bundle"
    bundle_path.parent.mkdir(parents=True)
    bundle_path.write_bytes(bundle_payload)
    outside_setup = tmp_path / "outside-setup"
    outside_setup.mkdir()
    (outside_setup / "setup.json").write_text("{}", encoding="utf-8")
    (outside_setup / "setup.log").write_text("setup\n", encoding="utf-8")
    symlink_or_skip(
        stage_dir / "workspace-setup",
        outside_setup,
        target_is_directory=True,
    )
    payload = _workspace_state_payload(plan, bundle_payload)
    payload["setup"] = {
        "metadata_path": "workspace-setup/setup.json",
        "log_path": "workspace-setup/setup.log",
    }
    state_path = stage_dir / "workspace-state.json"
    state_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    with pytest.raises(RuntimeError, match="Workspace setup artifact is missing"):
        build_node_workspace_descriptor(plan.nodes[0], plan, output)


@pytest.mark.parametrize("branch_export", [False, True])
@pytest.mark.parametrize("symlink", [False, True])
@pytest.mark.parametrize("publication_failure", [False, True])
@pytest.mark.parametrize(
    ("node_id", "filename_prefix"),
    [
        ("a", "a"),
        ("Build.A!", "build.a"),
        ("Ünicode", "-nicode"),
        ("a" * 200, "a" * 161),
    ],
)
def test_refresh_node_workspace_descriptor_updates_manifest_from_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    branch_export: bool,
    symlink: bool,
    publication_failure: bool,
    node_id: str,
    filename_prefix: str,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    plan.nodes[0] = plan.nodes[0].model_copy(update={"id": node_id})
    stage_dir = output.create_node_dir(node_artifact_request("a"))
    bundle_payload = b"bundle"
    bundle_path = stage_dir / "workspace-bundles" / "a.bundle"
    bundle_path.parent.mkdir(parents=True)
    bundle_path.write_bytes(bundle_payload)
    state_path = stage_dir / "workspace-state.json"
    state_payload = _workspace_state_payload(plan, bundle_payload)
    state_payload["node_id"] = node_id
    state_path.write_text(json.dumps(state_payload), encoding="utf-8")
    manifest = make_run_manifest(output.run_id, output.run_key_name)
    descriptor = write_result(output.results_dir, "a-result.md", "a output")
    node_state = make_node_state(manifest, node_id, [descriptor]).model_copy(
        update={
            "run_id": output.run_id,
            "run_key_name": output.run_key_name,
            "workspace": build_node_workspace_descriptor(plan.nodes[0], plan, output),
        }
    )
    node_manifest_path = output.write_node_success_state(node_state)
    digest = hashlib.sha256(node_id.encode()).hexdigest()[:12]
    assert node_manifest_path.relative_to(output.stages_dir).as_posix() == (
        f"manifests/nodes/{filename_prefix}--{digest}.json"
    )
    original = node_manifest_path.read_bytes()
    if symlink:
        target = tmp_path / "original-node-state.json"
        node_manifest_path.rename(target)
        symlink_or_skip(node_manifest_path, target)
    state_payload["workspace"]["retention"] = "deleted"
    state_payload["workspace"]["retained_reason"] = None
    state_path.write_text(json.dumps(state_payload), encoding="utf-8")

    original_replace = Path.replace

    def fail_manifest_replace(path: Path, target: Path) -> Path:
        if target == node_manifest_path:
            raise OSError("publication failed")
        return original_replace(path, target)

    if publication_failure:
        monkeypatch.setattr(Path, "replace", fail_manifest_replace)

    def refresh() -> Path | None:
        if branch_export:
            return record_node_branch_export(
                plan, plan.nodes[0], output.stages_dir, state_path
            )
        return refresh_node_workspace_descriptor(plan.nodes[0], plan, output)

    if branch_export and symlink:
        assert refresh() is None
        assert node_manifest_path.is_symlink()
        assert node_manifest_path.read_bytes() == original
        return
    if publication_failure:
        with pytest.raises(OSError, match="publication failed"):
            refresh()
        assert node_manifest_path.read_bytes() == original
        assert not list(node_manifest_path.parent.glob(".*.tmp"))
        return

    assert refresh() == (None if branch_export else node_manifest_path)
    refreshed = json.loads(node_manifest_path.read_text(encoding="utf-8"))
    expected = node_state.model_dump(mode="json", exclude_none=True)
    expected["workspace"] = build_node_workspace_descriptor(plan.nodes[0], plan, output)
    assert node_manifest_path.read_bytes() == (
        json.dumps(expected, allow_nan=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    assert not node_manifest_path.is_symlink()
    if symlink:
        assert target.read_bytes() == original
    workspace_state = refreshed["workspace"]["states"][0]
    assert workspace_state["workspace"]["retention"] == "deleted"
    assert workspace_state["workspace"]["retained_reason"] is None


@pytest.mark.parametrize("malformed", [False, True])
def test_branch_export_parses_manifest_before_skipping_absent_stage(
    tmp_path: Path, malformed: bool
) -> None:
    plan = make_plan()
    node = plan.nodes[0].model_copy(
        update={
            "artifact_contract": plan.nodes[0].artifact_contract.model_copy(
                update={"stage_path": None}
            )
        }
    )
    path = tmp_path / "manifests" / "nodes" / build_node_state_filename(node.id)
    path.parent.mkdir(parents=True)
    state = make_node_state(
        make_run_manifest(plan.run_id, plan.run_key_name), node.id, []
    )
    original = "{" if malformed else state.model_dump_json()
    path.write_text(original, encoding="utf-8")
    state_path = tmp_path / "workspace-state.json"
    state_path.write_text(
        json.dumps(_workspace_state_payload(_workspace_plan(), b"bundle"))
    )

    if malformed:
        with pytest.raises(ValidationError):
            record_node_branch_export(plan, node, tmp_path, state_path)
    else:
        assert record_node_branch_export(plan, node, tmp_path, state_path) is None
    assert path.read_text(encoding="utf-8") == original


def test_branch_export_rebudgets_optional_history_after_fulfillment(
    tmp_path: Path,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path)
    plan = _workspace_plan()
    node = plan.nodes[0]
    node.memory = True
    node.execution_policy.depth = 400
    stage = output.create_node_dir(node_artifact_request(node.id))
    bundle = stage / "workspace-bundles" / "a.bundle"
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(b"bundle")
    state_path = stage / "workspace-state.json"
    state_path.write_bytes(
        json.dumps(_workspace_state_payload(plan, b"bundle")).encode()
    )
    manifest = make_run_manifest(output.run_id, output.run_key_name)
    result = write_result(output.results_dir, "a-result.md", "a output")
    state = make_node_state(manifest, node.id, [result])
    state.workspace = build_node_workspace_descriptor(node, plan, output)
    task = node.provider_records[0].task_id
    publications = {stage / f"{task}_round{i}.md": (7, "a" * 64) for i in range(1, 401)}
    selected = (next(reversed(publications)),)
    retain_memory_outputs(state, node, output.stages_dir, selected, publications)
    path = output.write_node_success_state(state)
    assert path.stat().st_size <= STRUCTURED_LIMIT_BYTES
    assert state.memory_outputs and state.omitted_memory_outputs

    record_node_branch_export(plan, node, output.stages_dir, state_path)

    raw = path.read_bytes()
    assert len(raw) <= STRUCTURED_LIMIT_BYTES
    refreshed = NodeState.model_validate_json(raw)
    assert refreshed.workspace == build_node_workspace_descriptor(node, plan, output)
    assert refreshed.workspace["states"][0]["branch_export"]["status"] == "fulfilled"
    assert refreshed.artifacts == state.artifacts
    assert refreshed.memory_outputs and refreshed.memory_outputs[0].selected
    kept = len(refreshed.memory_outputs)
    assert refreshed.memory_outputs == state.memory_outputs[:kept]
    assert refreshed.omitted_memory_outputs == len(publications) - kept
    assert refreshed.omitted_memory_outputs > state.omitted_memory_outputs


def _workspace_plan():
    plan = make_plan()
    policy = workspace_selection_record(
        enabled=True,
        kind="worktree",
        clean_start="strict",
        materialization="worktree_checkout",
    )
    return plan.model_copy(
        update={
            "nodes": [
                plan.nodes[0].model_copy(update={"workspace_policy": policy}),
                plan.nodes[1],
            ],
            "workspace_source": make_workspace_source_snapshot(),
            "runtime_config_snapshot": {
                "schema_version": SCHEMA_VERSION,
                "invoker": {
                    "implementation": "mock",
                    "capabilities": {
                        "workspace": {
                            "honors_cwd": True,
                            "launch_mode": "mock_no_child_process",
                            "controlled_child_environment": False,
                        }
                    },
                },
            },
        }
    )


def _workspace_state_payload(plan, bundle_payload: bytes) -> dict[str, object]:
    source = plan.workspace_source
    assert source is not None
    return {
        "version": SCHEMA_VERSION,
        "run_id": plan.run_id,
        "run_key_name": plan.run_key_name,
        "workflow_name": plan.workflow_name,
        "workflow_signature": plan.workflow_signature,
        "node_id": "a",
        "task_id": "alpha",
        "provider": "codex",
        "role": "executor",
        "round_num": 1,
        "audit_round_num": None,
        "status": "succeeded",
        "workspace_kind": "worktree",
        "logical_worktree_name": "primary",
        "clean_start": "strict",
        "worktree_contract": WORKTREE_CONTRACT_PAYLOAD,
        "git": {
            "object_format": source.object_format,
            "repo_id": source.repository_id,
            "run_base_commit": source.run_base_commit,
            "source_tree": source.source_tree,
            "worktree_config_active": False,
        },
        "source": {
            "kind": "project",
            "node_id": None,
            "commit": source.run_base_commit,
            "tree": source.source_tree,
            "candidate_sequence": None,
        },
        "invoker": {
            "implementation": "mock",
            "honors_cwd": True,
            "launch_mode": "mock_no_child_process",
            "controlled_child_environment": False,
        },
        "invocation_source": {
            "source_kind": "project",
            "source_node_id": None,
            "source_commit": source.run_base_commit,
            "source_tree": source.source_tree,
            "candidate_sequence": None,
        },
        "workspace": {
            "path": None,
            "effective_cwd": None,
            "cache_key": "workspace-a",
            "materialization": "worktree_checkout",
            "writable": True,
            "lineage_producer": True,
            "retention": "retained",
            "retained_reason": "cleanup_on_success_false",
            "project_root_relative_path": ".",
        },
        "execution": {
            "cache_root": "/tmp/crewplane-cache",
            "workspace_path": "/tmp/workspace-a",
            "checkout_root": "/tmp/workspace-a/checkout",
            "effective_cwd": "/tmp/workspace-a/checkout",
        },
        "child_process_environment": {"required": True, "applied": False},
        "result": {
            "candidate_commit": "a" * 40,
            "result_commit": "b" * 40,
            "candidate_tree": "c" * 40,
            "result_tree": "d" * 40,
            "changed_path_count": 1,
            "empty_result": False,
            "final_head": "b" * 40,
            "unreachable_provider_objects_scanned": False,
        },
        "refs": {
            "candidate": "refs/crewplane/runs/run/a/a/candidate",
            "result": "refs/crewplane/runs/run/a/a/result",
        },
        "bundle": {
            "path": "a/workspace-bundles/a.bundle",
            "sha256": hashlib.sha256(bundle_payload).hexdigest(),
            "size_bytes": len(bundle_payload),
            "verified": True,
        },
        "rendered_workspace_files": [
            {
                "occurrence_id": "a:prompt:file:src/app.py",
                "invocation_id": "a.alpha",
                "source_kind": "project",
                "source_commit": source.run_base_commit,
                "source_tree": source.source_tree,
                "workspace_relative_path": "src/app.py",
                "injected_sha256": hashlib.sha256(b"content").hexdigest(),
            }
        ],
        "diagnostics": [],
        "updated_at": "2026-06-09T12:00:00+00:00",
    }


def test_workspace_descriptor_lookup_matches_node_and_existing_directory(
    tmp_path: Path,
) -> None:
    stage_dir = tmp_path / "compiled-stage"
    lookup = WorkspaceDescriptorLookup(tmp_path, "a", stage_dir)
    assert lookup.get_node_dir(node_artifact_request("a")) is None
    with pytest.raises(RuntimeError, match="has no stage directory"):
        plan = _workspace_plan()
        build_node_workspace_descriptor(plan.nodes[0], plan, lookup)
    stage_dir.mkdir()
    assert lookup.get_node_dir(node_artifact_request("a")) == stage_dir
    assert lookup.get_node_dir(node_artifact_request("b")) is None
