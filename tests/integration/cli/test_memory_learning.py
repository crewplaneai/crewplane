from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from typer.testing import CliRunner

import crewplane.cli.app as cli
from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
from crewplane.artifacts.manager import OutputManager
from crewplane.artifacts.memory.evidence import capture_evidence
from crewplane.cli.memory.extraction import ExtractionCleanupError
from crewplane.cli.run.observability import WorkflowCancelledByUser
from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.preflight.source import load_workflow_source_for_preflight
from crewplane.version import SCHEMA_VERSION
from tests.helpers.foreach import (
    copy_foreach_fixture,
    workflow_document,
    write_workflow_document,
)
from tests.helpers.memory import initialize_memory, lesson_document
from tests.helpers.platforms import requires_project_memory
from tests.helpers.project_memory import (
    compile_memory_workflow,
    markdown_memory,
    memory_config,
)
from tests.integration.cli.workflow_runner_support import mock_runner_config

pytestmark = requires_project_memory


def learning_project(tmp_path: Path, repeat: int | None = None, failed: bool = False):
    from crewplane.cli.memory.setup_project import initialize_directory

    initialize_directory(tmp_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "memory.md").write_text(
        "Preserve protected reads. Agent reports tests passed.",
        encoding="utf-8",
        newline="\n",
    )
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True}
    )
    config_path = tmp_path / ".crewplane/config.yml"
    config_path.write_text(
        yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8", newline="\n"
    )
    nodes = [{"id": "memory", "mode": "parallel", "providers": ["alpha"]}]
    if failed:
        nodes.append(
            {
                "id": "fail",
                "mode": "parallel",
                "providers": ["alpha"],
                "needs": ["memory"],
            }
        )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "name": "Learn",
        "memory": True,
        "nodes": nodes,
    }
    if repeat is not None:
        payload["repeat_force_run_count"] = repeat
    workflow = tmp_path / "workflow.task.md"
    workflow.write_text(
        "---\n"
        + yaml.safe_dump(payload)
        + "---\n\n## memory\n\nProtect project paths.\n"
        + ("\n## fail\n\nThis missing fixture deliberately fails.\n" if failed else ""),
        encoding="utf-8",
        newline="\n",
    )
    return fixtures, config_path, workflow


def prepare_extraction_fixture(
    monkeypatch,
    fixtures: Path,
    observed: list,
    title: str = "Protected paths",
    body: str = "Keep protected project reads.",
    additional_lessons: tuple[tuple[str, str], ...] = (),
    evidence_count: int = 1,
    tags: tuple[str, ...] = (),
):
    original = cli.workflow_runner.execute_workflow_run

    async def run_and_prepare(*args, **kwargs):
        completed = await original(*args, **kwargs)
        observed.append(completed)
        if completed.can_learn and any(node.memory for node in completed.plan.nodes):
            packet = capture_evidence(
                completed.plan, completed.stages_dir, completed.results_dir
            )
            document = lesson_document(
                *(
                    LessonProposal(
                        title=lesson_title,
                        body=lesson_body,
                        tags=tags,
                        evidence_ids=tuple(
                            item.evidence_id
                            for item in packet.evidence[:evidence_count]
                        ),
                    )
                    for lesson_title, lesson_body in (
                        (title, body),
                        *additional_lessons,
                    )
                )
            )
            (fixtures / "extract.md").write_text(
                "```crewplane-memory-candidates\n"
                + document.model_dump_json()
                + "\n```",
                encoding="utf-8",
                newline="\n",
            )
        return completed

    monkeypatch.setattr(cli.workflow_runner, "execute_workflow_run", run_and_prepare)


@pytest.mark.parametrize("nodes", [("memory", "audit"), ("memory", "audit", "standby")])
def test_short_lesson_citing_long_reports_fits_default_recall(
    tmp_path, monkeypatch, nodes
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    graph, body = workflow_document(workflow)
    for node in nodes[1:]:
        graph["nodes"].append({"id": node, "mode": "parallel", "providers": ["alpha"]})
        body += f"\n## {node}\n\nAudit the ledger.\n"
    write_workflow_document(workflow, graph, body)
    for node in nodes:
        separator = " " if node == "audit" else "\n"
        report = (
            f"Verified {node} standby."
            + (separator + "All ledger offsets match.") * 190
        )
        (fixtures / f"{node}.md").write_bytes(report.encode())
    runs = []
    lesson = "Wait for the standby before rotating the ledger."
    prepare_extraction_fixture(
        monkeypatch,
        fixtures,
        runs,
        "Ledger rotation",
        lesson,
        evidence_count=len(nodes),
    )
    runner = CliRunner()

    run = runner.invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert run.exit_code == 0, run.output
    search = runner.invoke(cli.app, ["memory", "search", "Ledger rotation"])

    assert search.exit_code == 0, search.output
    assert lesson in search.output
    (parent,) = runs
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert receipt["saved_count"] == 1
    (proposal,) = receipt["proposals"]
    assert proposal["markdown"] in search.output
    assert proposal["markdown"] in parent.summary_path.read_text(encoding="utf-8")
    assert proposal["markdown"].count("Excerpt shortened.") == len(nodes)
    assert {item["node_id"] for item in proposal["evidence"]} == set(nodes)
    for item in proposal["evidence"]:
        assert len(item["excerpt"]) == 4096
        assert f"Verified {item['node_id']} standby." in proposal["markdown"]
        assert item["evidence_id"] in proposal["markdown"]
        assert item["source_locator"] in proposal["markdown"]
        assert item["source_sha256"] in proposal["markdown"]
        assert all(entry in proposal["markdown"] for entry in item["provenance"])
    assert all(limit in proposal["markdown"] for limit in proposal["qualifications"])


def parent_manifests(root: Path):
    manifests = [
        json.loads(path.read_bytes())
        for path in (root / ".crewplane/execution-stages").glob("*/manifests/run.json")
    ]
    return [manifest for manifest in manifests if manifest["workflow_name"] == "Learn"]


def test_normal_run_learns_noninteractively_without_node_name_collision(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed)
    runner = CliRunner()
    result = runner.invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 0, result.output
    parent = completed[0]
    assert parent.can_learn
    assert (parent.stages_dir / "memory").is_dir()
    assert (parent.stages_dir / "manifests/memory/evidence.json").is_file()
    assert (parent.results_dir / "memory-result.md").is_file()
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert receipt["saved_count"] == receipt["new_proposal_count"] == 1, (
        result.output,
        receipt,
    )
    assert receipt["manual_action_count"] == 0
    proposal = receipt["proposals"][0]
    assert (
        proposal["markdown"] in (tmp_path / ".crewplane/memory/MEMORY.md").read_text()
    )
    assert proposal["markdown"] in (parent.stages_dir / "logs/summary.md").read_text()
    search = runner.invoke(cli.app, ["memory", "search", "protected paths"])
    assert search.exit_code == 0 and "Keep protected project reads." in search.output
    claim = runner.invoke(cli.app, ["memory", "search", "tests passed"])
    assert claim.exit_code == 0 and "Keep protected project reads." in claim.output
    unrelated = runner.invoke(
        cli.app, ["memory", "search", "fix generated output indentation"]
    )
    assert (
        unrelated.exit_code == 0 and "No memory context selected." in unrelated.output
    )
    report = runner.invoke(
        cli.app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert report.exit_code == 0, report.output
    assert "0 newly emitted proposals" in report.output
    assert "Keep protected project reads." in report.output


@pytest.mark.parametrize(
    ("learn", "status", "reason"),
    [
        (False, "skipped", "learning_disabled"),
        (True, "failed", "missing_extractor"),
    ],
)
def test_yaml_extractor_lookup_only_affects_learning(
    tmp_path, monkeypatch, learn, status, reason
):
    monkeypatch.chdir(tmp_path)
    _, config, workflow = learning_project(tmp_path)
    initialize_memory(
        tmp_path,
        LessonProposal(title="Protect project paths", body="Resolve paths safely."),
    )
    data = yaml.safe_load(config.read_bytes())
    data["settings"]["memory"] = {"learn": learn, "extractor": "removed-agent"}
    config.write_bytes(yaml.safe_dump(data).encode())

    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    (plan,) = tmp_path.glob(
        ".crewplane/execution-stages/*/preflight/execution-plan.json"
    )
    assert any(
        "Resolve paths safely." in selection["rendered"]
        for selection in json.loads(plan.read_bytes())["memory_selections"]
    )
    (receipt,) = tmp_path.glob(".crewplane/execution-results/*/memory-learning.json")
    report = json.loads(receipt.read_bytes())
    assert report["extraction_status"] == status
    assert report["extraction_reason_code"] == reason
    assert report["child_artifact"] is None


@pytest.mark.parametrize("providers", [["alpha"], ["alpha", "alpha"]])
def test_lessons_citing_one_stage_result_move_to_the_same_topic(
    tmp_path, monkeypatch, providers
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    graph, body = workflow_document(workflow)
    graph["nodes"][0]["providers"] = providers
    write_workflow_document(workflow, graph, body)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    root.write_bytes(
        root.read_bytes()
        + "".join(
            f"\n## Runbook {i}\n\nCheck service {i}.\n" for i in range(16)
        ).encode()
    )
    runs = []
    lessons = (
        ("Queue drains", "Drain inflight jobs before stopping."),
        ("Queue retries", "Bound retries for each queue."),
        ("Queue order", "Preserve job order."),
        ("Queue names", "Assign distinct queue names."),
    )
    (fixtures / "memory.md").write_bytes(" ".join(body for _, body in lessons).encode())
    prepare_extraction_fixture(
        monkeypatch,
        fixtures,
        runs,
        *lessons[0],
        additional_lessons=lessons[1:],
        tags=("Queues",),
    )
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 0, result.output
    (parent,) = runs
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert receipt["saved_count"] == 4
    assert receipt["organization_status"] == "succeeded", receipt["organization_reason"]
    topic = root.with_name("queues.md")
    published = topic.read_text()
    assert "[queues](queues.md)" in root.read_text()
    for proposal in receipt["proposals"]:
        assert proposal["actual_paths"] == [str(topic)]
        assert proposal["markdown"] in published
        (source,) = proposal["evidence"]
        assert source["excerpt"] == Path(source["source_locator"]).read_bytes().decode()
        assert source["excerpt"].startswith("# memory Results\n")
        assert "> # memory Results" not in proposal["markdown"]
        assert "> ## Output" not in proposal["markdown"]
        if len(providers) == 2:
            assert "> alpha (executor 1)" in proposal["markdown"]
            assert "> alpha (executor 2)" in proposal["markdown"]


@pytest.mark.parametrize(
    ("root", "saved"),
    [
        (b"# Project memory #\n", True),
        (b"Project memory\n==============\n", True),
        (b"# Linux only\n", False),
        (b"# Project memory #\n\nOnly for Linux hosts.\n", False),
    ],
)
def test_learning_respects_root_heading_meaning(tmp_path, monkeypatch, root, saved):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path, repeat=2 if saved else None)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical.write_bytes(root)
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 0, result.output
    report = json.loads(
        (completed[0].results_dir / "memory-learning.json").read_bytes()
    )
    (proposal,) = report["proposals"]
    if saved:
        assert proposal["disposition"] == "saved"
        assert canonical.read_bytes().startswith(root)
        assert proposal["markdown"].encode() in canonical.read_bytes()
        repeated = json.loads(
            (completed[1].results_dir / "memory-learning.json").read_bytes()
        )
        assert repeated["duplicate_count"] == 1
    else:
        assert proposal["reason"] == "unsafe_markdown_append"
        assert canonical.read_bytes() == root


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Step 1", "Protect project paths and run Check 1 and Check 2 below."),
        (
            "Protected paths",
            "### Step 1\n\nProtect project paths and run Check 1 and Check 2 below.",
        ),
        (
            "Protected paths (run Check 1 and Check 2 below)",
            "Protect project paths.",
        ),
        (
            "Verification (run Check 2 below)",
            "Protect project paths.",
        ),
    ],
    ids=["step-title", "step-in-body", "ordinary-title-request", "verification-title"],
)
def test_guarded_learning_saves_only_complete_procedures(
    tmp_path, monkeypatch, complete, title, body
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(
        tmp_path, repeat=2 if complete else None
    )
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes()
    if complete:
        body += "\n\n### Check 1\n\nVerify the lease.\n\n### Check 2\n\nVerify the queue length."
    observed = []
    prepare_extraction_fixture(
        monkeypatch,
        fixtures,
        observed,
        title,
        body,
    )

    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    parent = observed[0]
    report = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    (proposal,) = report["proposals"]
    if complete:
        assert report["saved_count"] == 1
        assert proposal["markdown"].encode() in canonical.read_bytes()
        second = observed[1]
        selection = (second.stages_dir / "preflight/memory-selection.json").read_bytes()
        assert b"Verify the lease." in selection
        assert b"Verify the queue length." in selection
        if title == "Step 1":
            edited = canonical.read_bytes().replace(
                b"## Step 1\n\n<!--",
                b"## Step 1\n\nRestart only the active queue.\n\n<!--",
            )
            canonical.write_bytes(
                edited.replace(b"### Check 2\n\nVerify the queue length.\n\n", b"")
            )
            recalled = CliRunner().invoke(
                cli.app, ["memory", "search", "Protect project paths"]
            )
            assert recalled.exit_code == 0, recalled.output
            assert body not in recalled.output
    else:
        assert report["saved_count"] == 0
        assert report["manual_action_count"] == 1
        assert proposal["disposition"] == "unsaved"
        assert proposal["reason"] == "unsafe_markdown_append"
        assert Path(proposal["intended_path"]) == canonical.resolve()
        assert proposal["actual_paths"] == []
        assert body in proposal["markdown"]
        assert (
            proposal["markdown"] in (parent.stages_dir / "logs/summary.md").read_text()
        )
        assert canonical.read_bytes() == before


@pytest.mark.parametrize(
    "interrupted", [False, pytest.param(True, marks=pytest.mark.race)]
)
@pytest.mark.parametrize(
    ("title", "body", "reason"),
    [
        (
            "Queue restart policy",
            "Protect project paths and run Check 1 below.",
            "unsafe_markdown_append",
        ),
        (
            "Step 1",
            "Protect project paths.\n\n```text\nUnclosed example.",
            "unsafe_markdown_append",
        ),
        (
            "Step 1",
            "Protect project paths.\n\n> Run Check 1 below before continuing.",
            "unsafe_markdown_append",
        ),
        (
            "Step 1",
            "Protect project paths and run Check 1 below.\n\n1. **Check 1:**",
            "unsafe_markdown_append",
        ),
        (
            "Queue restart policy",
            "Protect project paths and run the following checks.\n\n1. Check 1: Verify the lease.\n2. **Check 2:**",
            "unsafe_markdown_append",
        ),
        (
            "Queue restart policy (run Check 1 below)",
            "Protect project paths.",
            "unsafe_markdown_append",
        ),
        (
            "Verification (run Check 2 below)",
            "Protect project paths.",
            "unsafe_markdown_append",
        ),
        (
            "Step 1",
            "Protect project paths and run the following checks."
            "\n\n### Check 1\n\nVerify the lease.\n\n### Final check",
            "unsafe_markdown_append",
        ),
        (
            "Project paths",
            "Protect project paths.\n\n<span" + " x" * 4097 + ">Read safely.</span>",
            "capacity_limit",
        ),
    ],
    ids=[
        "ordinary-title",
        "unclosed-fence",
        "quoted-warning",
        "empty-check",
        "empty-sequence-member",
        "forward-request-in-title",
        "verification-title",
        "empty-final-heading",
        "html-attribute-limit",
    ],
)
def test_learning_publishes_compatible_lesson_and_recovers_mixed_batch(
    tmp_path, monkeypatch, interrupted, title, body, reason
):
    from crewplane.artifacts.memory import writer
    from crewplane.artifacts.memory.publication_journal import read_journal

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    observed = []
    prepare_extraction_fixture(
        monkeypatch,
        fixtures,
        observed,
        title,
        body,
        (("Workspace reads", "Keep protected workspace reads."),),
    )
    if interrupted:
        write_journal = writer.write_journal

        def interrupt_after_publish(results, journal):
            if journal.operations[0].observed:
                raise RuntimeError("interrupted after canonical publication")
            write_journal(results, journal)

        monkeypatch.setattr(writer, "write_journal", interrupt_after_publish)

    runner = CliRunner()
    result = runner.invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    parent = observed[0]
    receipt_path = parent.results_dir / "memory-learning.json"
    assert result.exit_code == 0, result.output
    if interrupted:
        assert "Project memory reporting failed separately" in result.output
        prepared = json.loads(receipt_path.read_bytes())
        assert [p["disposition"] for p in prepared["proposals"]] == [
            "pending",
            "pending",
        ]
        report = runner.invoke(
            cli.app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert report.exit_code == 0, report.output
        assert "0 newly emitted proposals" in report.output

    report = json.loads(receipt_path.read_bytes())
    assert report["saved_count"] == report["manual_action_count"] == 1
    rejected, saved = report["proposals"]
    assert rejected["disposition"] == "unsaved"
    assert rejected["reason"] == reason
    assert Path(rejected["intended_path"]) == canonical.resolve()
    assert rejected["markdown"] in (parent.stages_dir / "logs/summary.md").read_text()
    assert rejected["markdown"].encode() not in canonical.read_bytes()
    assert saved["markdown"].encode() in canonical.read_bytes()
    journal = read_journal(parent.results_dir)
    assert journal.operations[0].proposals == (saved["proposal_id"],)
    assert journal.incomplete_proposals + journal.capacity_proposals == (
        rejected["proposal_id"],
    )


def test_empty_topic_preserves_recall_and_learning(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    observed = []
    prepare_extraction_fixture(monkeypatch, fixtures, observed)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical.write_bytes(
        b"# Project memory\n\n## Project paths\n\nProtect project paths by checking the root.\n"
    )
    topic = canonical.with_name("notes.md")
    topic.touch()

    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    (parent,) = observed
    selection = (parent.stages_dir / "preflight/memory-selection.json").read_bytes()
    assert b"Protect project paths by checking the root." in selection
    report = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert report["saved_count"] == 1, report
    assert b"Keep protected project reads." in canonical.read_bytes()
    assert topic.read_bytes() == b""


@pytest.mark.race
@pytest.mark.parametrize("invalid_baseline", [False, True])
def test_disabling_selected_config_during_parent_run_skips_extraction(
    tmp_path, monkeypatch, invalid_baseline
):
    from crewplane.cli.memory import learning

    monkeypatch.chdir(tmp_path)
    _, default_config, workflow = learning_project(tmp_path)
    config = default_config.with_name("selected.yml")
    config.write_bytes(default_config.read_bytes())
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes()
    observed = []
    execute_parent = cli.workflow_runner.execute_workflow_run

    async def finish_parent_with_learning_disabled(*args, **kwargs):
        completed = await execute_parent(*args, **kwargs)
        observed.append(completed)
        payload = yaml.safe_load(config.read_bytes())
        payload["settings"]["memory"]["learn"] = False
        config.write_bytes(yaml.safe_dump(payload).encode())
        if invalid_baseline:
            canonical.with_name("broken.md").write_bytes(b"\xff")
        return completed

    monkeypatch.setattr(
        cli.workflow_runner,
        "execute_workflow_run",
        finish_parent_with_learning_disabled,
    )
    extract = AsyncMock(wraps=learning.execute_extraction)
    monkeypatch.setattr(learning, "execute_extraction", extract)

    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    extract.assert_not_called()
    (parent,) = observed
    report = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert report["extraction_status"] == "skipped"
    assert report["extraction_reason_code"] == "learning_disabled"
    assert report["proposals"] == []
    assert "Learning skipped because memory learning is disabled" in result.output
    assert not (parent.stages_dir / "manifests/memory/evidence.json").exists()
    assert canonical.read_bytes() == before
    assert parent_manifests(tmp_path)[0]["status"] == "succeeded"


@pytest.mark.race
def test_disabling_selected_config_during_extraction_keeps_manual_proposal(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fixtures, default_config, workflow = learning_project(tmp_path)
    config = default_config.with_name("selected.yml")
    config.write_bytes(default_config.read_bytes())
    observed = []
    prepare_extraction_fixture(monkeypatch, fixtures, observed)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes()
    invoke = MockAgentInvoker.invoke

    async def disable_during_extraction(self, *args, **kwargs):
        result = await invoke(self, *args, **kwargs)
        if (fixtures / "extract.md").exists():
            payload = yaml.safe_load(config.read_bytes())
            payload["settings"]["memory"]["learn"] = False
            config.write_bytes(yaml.safe_dump(payload).encode())
        return result

    monkeypatch.setattr(MockAgentInvoker, "invoke", disable_during_extraction)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    assert parent_manifests(tmp_path)[0]["status"] == "succeeded"
    assert canonical.read_bytes() == before
    assert yaml.safe_load(default_config.read_bytes())["settings"]["memory"]["learn"]
    (parent,) = observed
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    (proposal,) = receipt["proposals"]
    assert proposal["disposition"] == "unsaved"
    assert proposal["reason"] == "learning_disabled"
    assert proposal["intended_path"] == str(canonical)
    assert proposal["markdown"] in parent.summary_path.read_text()
    assert "Keep protected project reads." in result.output


@pytest.mark.race
@pytest.mark.parametrize("disable_before", ["copy", "links", "remove"])
def test_disabling_selected_config_stops_each_organizer_publication(
    tmp_path, monkeypatch, disable_before
):
    from crewplane.artifacts.memory import organizer
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.cli.memory.learning import learn_from_run
    from tests.helpers.memory_runtime import setup_parent, write_extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    selected = tmp_path / "selected.yml"
    enabled = config.model_dump(mode="json")
    selected.write_bytes(yaml.safe_dump(enabled).encode())
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = root.with_name("queues.md")
    topic.write_bytes(b"# Queues\n\nExisting procedure.\n")
    handbook = root.with_name("handbook.md")
    original_link = b"See [lesson](MEMORY.md#protected-reads).\n"
    handbook.write_bytes(original_link)
    write_extraction(fixtures, packet, tags=("Queues",))
    publish = organizer.publish_operation

    def disable_before_publication(
        fd, snapshot, operation, data, learning_enabled=None
    ):
        if operation.stage == disable_before:
            enabled["settings"]["memory"]["learn"] = False
            selected.write_bytes(yaml.safe_dump(enabled).encode())
        publish(fd, snapshot, operation, data, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", disable_before_publication)
    outcome = asyncio.run(learn_from_run(config, parent, console, selected))

    assert outcome.counts()["saved_count"] == 1
    assert outcome.organization_status in {"deferred", "unconfirmed"}
    assert "disabled" in outcome.organization_reason.lower()
    assert b"Keep protected project reads." in root.read_bytes()
    assert (b"Keep protected project reads." in topic.read_bytes()) == (
        disable_before != "copy"
    )
    assert (handbook.read_bytes() == original_link) == (disable_before != "remove")
    assert read_outcome(parent.results_dir) == outcome


@pytest.mark.parametrize("failed", [False, True])
def test_run_reuses_the_adapter_summary_path_when_a_second_lookup_would_fail(
    tmp_path, monkeypatch, failed
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path, failed=failed)
    observed = []
    prepare_extraction_fixture(monkeypatch, fixtures, observed)
    original = OutputManager.get_run_summary_path
    resolved = set()

    def resolve(output):
        path = original(output)
        if output.run_key_name.startswith("learn--"):
            if path in resolved:
                raise OSError("Adapter summary lookup is no longer available.")
            resolved.add(path)
            path = output.stages_dir / "adapter-logs" / "execution.md"
            path.parent.mkdir()
        return path

    monkeypatch.setattr(OutputManager, "get_run_summary_path", resolve)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == int(failed), result.output
    parent = observed[0]
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert parent.summary_path == parent.stages_dir / "adapter-logs/execution.md"
    assert receipt["summary_path"] == str(parent.summary_path)
    assert receipt["saved_count"] == 1
    assert receipt["proposals"][0]["markdown"] in parent.summary_path.read_text()
    assert parent_manifests(tmp_path)[0]["status"] == (
        "failed" if failed else "succeeded"
    )


def test_each_repeat_pass_recalls_confirmed_lessons_and_reports_separately(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path, repeat=2)
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 0, result.output
    first, second = completed
    receipts = [
        json.loads((run.results_dir / "memory-learning.json").read_bytes())
        for run in completed
    ]
    assert receipts[0]["saved_count"] == 1
    assert receipts[1]["new_proposal_count"] == 0
    assert receipts[1]["duplicate_count"] == 1
    assert receipts[1]["manual_action_count"] == 0
    assert receipts[1]["identity"] != receipts[0]["identity"]
    assert not first.plan.memory_selections[0].rendered
    assert "Keep protected project reads." in second.plan.memory_selections[0].rendered
    assert first.plan.workflow_signature != second.plan.workflow_signature


def test_recall_keeps_generated_headings_qualifications_and_evidence_together(tmp_path):
    from crewplane.cli.memory.learning import learn_from_run
    from crewplane.cli.memory.preflight import search_memory
    from crewplane.core.config import MemorySettings
    from tests.helpers.memory_runtime import setup_parent, write_extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(
        fixtures,
        packet,
        body="Keep protected project reads.\n\n## Applicability\n\nOnly on Linux.",
        qualifications=("Use only in the active checkout.",),
    )
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.proposals[0].disposition == "saved"
    selection = asyncio.run(
        search_memory(tmp_path, "protected project reads", MemorySettings())
    )
    assert len(selection.selected) == 1
    assert outcome.proposals[0].markdown in selection.rendered
    assert "Only on Linux." in selection.rendered
    assert "Use only in the active checkout." in selection.rendered
    assert packet.evidence[0].source_sha256 in selection.rendered


def test_failed_parent_can_learn_earlier_completed_work_then_returns_failure(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path, repeat=3, failed=True)
    observed = []
    prepare_extraction_fixture(monkeypatch, fixtures, observed)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 1, result.output
    assert len(observed) == 1
    assert observed[0].can_learn and observed[0].outcome == "failed"
    assert parent_manifests(tmp_path)[0]["status"] == "failed"
    receipt = json.loads(
        (observed[0].results_dir / "memory-learning.json").read_bytes()
    )
    assert receipt["saved_count"] == 1
    (proposal,) = receipt["proposals"]
    assert any(
        "Parent workflow outcome: failed" in q for q in proposal["qualifications"]
    )
    packet = json.loads(
        (observed[0].stages_dir / "manifests/memory/evidence.json").read_bytes()
    )
    assert packet["parent_outcome"] == "failed"
    assert all(item["node_id"] == "memory" for item in packet["evidence"])


@pytest.mark.parametrize("failure", ["ordinary", "cleanup", "cancel"])
def test_optional_failure_isolation_and_fatal_cancellation_skip_review(
    tmp_path: Path, monkeypatch, failure
):
    monkeypatch.chdir(tmp_path)
    _fixtures, config, workflow = learning_project(tmp_path)
    error = {
        "ordinary": ValueError("invalid candidate result"),
        "cleanup": ExtractionCleanupError("unconfirmed extractor release"),
        "cancel": WorkflowCancelledByUser("extraction cancelled"),
    }[failure]
    extract = AsyncMock(side_effect=error)
    monkeypatch.setattr("crewplane.cli.run.passes.learn_from_run", extract)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == {"ordinary": 0, "cleanup": 1, "cancel": 130}[failure]
    assert parent_manifests(tmp_path)[0]["status"] == "succeeded"
    extract.assert_awaited_once()
    assert (
        tmp_path / ".crewplane/memory/MEMORY.md"
    ).read_text() == "# Project memory\n"
    if failure == "ordinary":
        assert "recorded parent result is unchanged" in " ".join(result.output.split())
    if failure == "cleanup":
        assert result.exception is error


@pytest.mark.parametrize("override", [None, "alpha"])
def test_imported_executor_order_survives_reverse_parallel_completion(
    tmp_path, monkeypatch, override
):
    from tests.integration.cli.repeat_force_run_support import (
        create_project,
        write_markdown_workflow,
    )

    project = create_project(tmp_path, None, 1)
    initialize_memory(tmp_path)
    monkeypatch.chdir(tmp_path)
    project.config["agents"]["beta"] = project.config["agents"]["alpha"].copy()
    project.config["settings"]["max_concurrent_nodes"] = 4
    project.config["settings"]["memory"] = {"extractor": override}
    project.workflow["imports"] = [{"path": "first.md", "as": "imported"}]
    write_markdown_workflow(
        project.workflow_path.with_name("first.md"),
        {
            "name": "First",
            "nodes": [
                {
                    "id": "excluded",
                    "mode": "parallel",
                    "providers": ["alpha"],
                    "memory": False,
                },
                {
                    "id": "participating",
                    "mode": "parallel",
                    "providers": ["beta", "alpha"],
                },
            ],
        },
        {"excluded": "Private", "participating": "Produce evidence"},
    )
    project.write()
    later_finished = asyncio.Event()
    finished = []
    extractor = []
    original = MockAgentInvoker.invoke

    async def invoke(
        self,
        config,
        model,
        prompt,
        output_file,
        cwd,
        log_file=None,
        invocation_context=None,
    ):
        node_id = invocation_context.node_id
        if node_id == "imported.participating":
            await asyncio.wait_for(later_finished.wait(), 10)
        if node_id == "extract":
            extractor.append(invocation_context.provider)
            output_file.write_bytes(
                b'```crewplane-memory-candidates\n{"schema_version":"1.0","lessons":[]}\n```'
            )
        else:
            await original(
                self,
                config,
                model,
                prompt,
                output_file,
                cwd,
                log_file,
                invocation_context,
            )
        finished.append(node_id)
        if node_id == "node0":
            later_finished.set()

    monkeypatch.setattr(MockAgentInvoker, "invoke", invoke)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert "No new lesson proposed." in result.output
    assert finished.index("node0") < finished.index("imported.participating")
    assert extractor == [override or "beta"]
    (packet_path,) = (tmp_path / ".crewplane/execution-stages").glob(
        "*/manifests/memory/evidence.json"
    )
    assert all(
        item["node_id"] != "imported.excluded"
        for item in json.loads(packet_path.read_bytes())["evidence"]
    )
    plan = json.loads(
        (packet_path.parents[2] / "preflight/execution-plan.json").read_bytes()
    )
    assert plan["default_memory_extractor"] == "beta"


def test_foreach_template_executor_precedes_later_parent_declaration(tmp_path):
    path = copy_foreach_fixture(tmp_path)
    parent, body = workflow_document(path)
    parent["nodes"][1]["memory"] = False
    write_workflow_document(path, parent, body)
    imported, body = workflow_document(tmp_path / "analyze.md")
    imported["nodes"][-1]["providers"] = ["beta"]
    write_workflow_document(tmp_path / "analyze.md", imported, body)
    initialize_memory(tmp_path)
    source = load_workflow_source_for_preflight(path, tmp_path)
    preview = compile_memory_workflow(
        tmp_path, source, markdown_memory(), memory_config()
    )
    assert not preview.has_errors(), preview.diagnostics
    assert preview.default_memory_extractor == "beta"


@pytest.mark.race
def test_organization_interference_reports_confirmed_copies_and_preserves_editor_bytes(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory import organizer
    from crewplane.cli.memory.learning import learn_from_run
    from tests.helpers.memory_runtime import setup_parent, write_extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = root.with_name("queues.md")
    topic.write_text("## Existing queues\n\nOld content.\n")
    separate = root.with_name("handbook.md")
    separate.write_text("User guide.\n")
    write_extraction(fixtures, packet, tags=("Queues",))
    original = organizer.publish_operation

    def edit_after_copy(fd, snapshot, operation, data, learning_enabled):
        if operation.stage == "remove":
            separate.write_text("Edited during organization.\n")
        original(fd, snapshot, operation, data, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", edit_after_copy)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.organization_status == "unconfirmed"
    assert outcome.counts()["saved_count"] == 1
    assert set(outcome.proposals[0].actual_paths) == {str(root), str(topic)}
    assert separate.read_text() == "Edited during organization.\n"
    assert str(topic) in (parent.stages_dir / "logs/summary.md").read_text()


def test_duplicate_displays_the_receipt_for_the_matched_signature_among_multiple_runs(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    target.write_text("## Protected paths\n\nCurrent user policy.\n")
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed)
    runner = CliRunner()
    args = ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    before = workflow.read_bytes()
    assert runner.invoke(cli.app, args).exit_code == 0
    workflow.write_bytes(
        before.replace(b"Protect project paths.", b"Review alternate behavior.")
    )
    assert runner.invoke(cli.app, args).exit_code == 0
    first, second = completed
    workflow.write_bytes(before)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "Historical learning report for " + first.plan.run_key_name in result.output
    assert str(first.results_dir / "memory-learning.json") in result.output
    assert str(second.results_dir / "memory-learning.json") not in result.output
