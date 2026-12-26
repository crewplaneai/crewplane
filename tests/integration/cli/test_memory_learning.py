from __future__ import annotations

import asyncio
import hashlib
import json
import sys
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
from tests.helpers.memory import compatible_lesson, initialize_memory, lesson_document
from tests.helpers.memory_runtime import select_candidates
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
                    compatible_lesson(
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


@pytest.mark.parametrize(
    "loss",
    [
        "history",
        "permissions",
        "denied",
        pytest.param("corrupt", marks=pytest.mark.race),
    ],
)
def test_current_permission_controls_replacement_after_loss(
    tmp_path, monkeypatch, loss
):
    import shutil
    from unittest.mock import Mock

    from crewplane.artifacts.memory import writer
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import replacement_decision

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    permissions = tmp_path / ".crewplane/memory-state/permissions.json"
    old = "Require one reviewer for each pull request."
    new = "Require two reviewers for each pull request."
    completed = []
    runner = CliRunner()
    args = [
        "run",
        "--tasks",
        str(workflow),
        "--config",
        str(config),
        "--no-live",
        "--force",
    ]

    def run():
        before = len(completed)
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert len(completed) == before + 1
        assert completed[-1].outcome == "succeeded"
        return read_outcome(completed[-1].results_dir)

    with monkeypatch.context() as patch:
        prepare_extraction_fixture(patch, fixtures, completed, body=old)
        assert run().counts()["added_count"] == 1
    original = root.read_bytes()
    (section,) = section_markdown(root.name, original)
    if loss == "permissions":
        permissions.unlink()
    elif loss == "history":
        for directory in ["execution-results", "execution-stages"]:
            shutil.rmtree(tmp_path / ".crewplane" / directory)
    elif loss == "corrupt":
        from crewplane.cli.memory import learning

        extract = learning.execute_extraction

        async def corrupt_during_extraction(*args, **kwargs):
            result = await extract(*args, **kwargs)
            permissions.write_bytes(b"{")
            return result

        monkeypatch.setattr(learning, "execute_extraction", corrupt_during_extraction)
    else:
        root.write_bytes(b"# Project memory\n")
        with monkeypatch.context() as patch:
            prepare_extraction_fixture(
                patch, fixtures, completed, body="Keep audit records."
            )
            patch.setattr(
                writer, "publish_operation", Mock(side_effect=PermissionError)
            )
            assert run().proposals[0].reason == "permission_denied"
        root.write_bytes(original)

    decision = replacement_decision(old, new)
    (fixtures / "memory.md").write_bytes(decision.encode())
    execute = cli.workflow_runner.execute_workflow_run

    async def replace_lesson(*args, **kwargs):
        parent = await execute(*args, **kwargs)
        completed.append(parent)
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        evidence = next(item for item in packet.evidence if decision in item.quote)
        document = lesson_document(
            LessonProposal(
                basis="adopted_decision",
                title="Review policy",
                body=new,
                evidence_ids=(evidence.evidence_id,),
                comparison=LessonComparison(
                    decision="replace",
                    section_ids=(section.identity,),
                    authority_evidence_id=evidence.evidence_id,
                    authority_quote=decision,
                ),
            )
        )
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
        return parent

    monkeypatch.setattr(cli.workflow_runner, "execute_workflow_run", replace_lesson)
    if loss == "history":
        assert run().counts()["updated_count"] == 1
        assert root.read_bytes() == original.replace(old.encode(), new.encode())
        root.write_bytes(original)
    blocked = run()
    assert blocked.proposals[0].disposition == "unsaved"
    assert blocked.proposals[0].markdown == f"- {new}"
    assert root.read_bytes() == original
    if loss == "permissions":
        assert not permissions.exists()
    if loss == "corrupt":
        assert permissions.read_bytes() == b"{"
        assert blocked.permission_issue == "unavailable"
        assert blocked.proposals[0].reason == "permissions_unavailable"
        assert (
            "Inspect .crewplane/memory-state/permissions.json"
            in Path(blocked.summary_path).read_text()
        )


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
    lesson = "Before ledger rotation, wait for the standby."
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
    assert lesson in parent.summary_path.read_text(encoding="utf-8")
    assert "Excerpt shortened." not in proposal["markdown"]
    assert {item["node_id"] for item in proposal["evidence"]} == set(nodes)
    for item in proposal["evidence"]:
        assert "excerpt" not in item
        assert f"Verified {item['node_id']} standby." not in proposal["markdown"]
        assert item["evidence_id"] not in proposal["markdown"]
        assert item["source_locator"] not in proposal["markdown"]
        assert item["source_sha256"] not in proposal["markdown"]
        assert (
            item["source_sha256"]
            == hashlib.sha256(Path(item["source_locator"]).read_bytes()).hexdigest()
        )
    assert receipt["proposals"][0][
        "qualifications"
    ]  # audit caveats retained, not pasted into advice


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
    assert (
        "Keep protected project reads."
        in (parent.stages_dir / "logs/summary.md").read_text()
    )
    search = runner.invoke(cli.app, ["memory", "search", "protected project reads"])
    assert search.exit_code == 0 and "Keep protected project reads." in search.output
    claim = runner.invoke(cli.app, ["memory", "search", "tests passed"])
    assert claim.exit_code == 0 and "No memory context selected." in claim.output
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
    assert "No new learning was run." in report.output
    assert "Keep protected project reads." in report.output


@pytest.mark.parametrize(
    ("already_current", "targets", "concurrent_edit"),
    [
        (False, ("alpha.md", "beta.md"), False),
        (False, ("alpha.md", "alpha.md"), False),
        (True, ("beta.md",), False),
        pytest.param(True, ("beta.md",), True, marks=pytest.mark.race),
    ],
    ids=[
        "distinct-targets",
        "repeated-target",
        "equivalent-elsewhere",
        "equivalent-elsewhere-after-edit",
    ],
)
def test_replacements_deduplicate_only_the_same_target(
    tmp_path, monkeypatch, already_current, targets, concurrent_edit
):
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    memory = tmp_path / ".crewplane/memory"
    old_rule = "Require one reviewer for each pull request."
    new_rule = "Require three reviewers for each pull request."
    completed = []
    runner = CliRunner()
    args = [
        "run",
        "--tasks",
        str(workflow),
        "--config",
        str(config),
        "--no-live",
        "--force",
    ]
    for topic in ("Alpha", "Beta"):
        destination = memory / f"{topic.lower()}.md"
        destination.write_bytes(f"# {topic}\n".encode())
        with monkeypatch.context() as patch:
            prepare_extraction_fixture(
                patch,
                fixtures,
                completed,
                title="Review policy",
                body=f"For {topic}, "
                + (new_rule if already_current and topic == "Alpha" else old_rule),
                tags=(topic,),
            )
            result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        initial = read_outcome(completed[-1].results_dir)
        assert initial.proposals[0].actual_paths == (str(destination),)

    before = {path.name: path.read_bytes() for path in memory.glob("*.md")}
    sections = {
        path: next(
            section
            for section in section_markdown(path, before[path])
            if section.markdown.startswith("- For ")
        )
        for path in set(targets)
    }
    from tests.helpers.memory import replacement_decision

    decisions = {
        path: replacement_decision(
            section.markdown, f"For {path.removesuffix('.md').title()}, {new_rule}"
        )
        for path, section in sections.items()
    }
    (fixtures / "memory.md").write_bytes("\n\n".join(decisions.values()).encode())
    execute = cli.workflow_runner.execute_workflow_run

    async def run_and_prepare_replacements(*args, **kwargs):
        parent = await execute(*args, **kwargs)
        completed.append(parent)
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        evidence = next(
            item
            for item in packet.evidence
            if all(text in item.quote for text in decisions.values())
        )
        document = lesson_document(
            *(
                LessonProposal(
                    basis="adopted_decision",
                    title="Updated review policy",
                    body=f"For {path.removesuffix('.md').title()}, {new_rule}",
                    evidence_ids=(evidence.evidence_id,),
                    comparison=LessonComparison(
                        decision="replace",
                        section_ids=(sections[path].identity,),
                        authority_evidence_id=evidence.evidence_id,
                        authority_quote=decisions[path],
                    ),
                )
                for path in targets
            )
        )
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
        return parent

    monkeypatch.setattr(
        cli.workflow_runner, "execute_workflow_run", run_and_prepare_replacements
    )
    if concurrent_edit:
        from crewplane.cli.memory import learning

        extract = learning.execute_extraction

        async def extract_then_edit(*args):
            result = await extract(*args)
            (memory / "concurrent.md").write_bytes(before[targets[0]])
            return result

        monkeypatch.setattr(learning, "execute_extraction", extract_then_edit)
    result = runner.invoke(cli.app, args)

    assert result.exit_code == 0, result.output
    report = read_outcome(completed[-1].results_dir)
    if concurrent_edit:
        assert report.counts()["updated_count"] == 0
        assert all(
            p.disposition == "unsaved" and p.reason == "source_changed"
            for p in report.proposals
        )
        assert all(
            (memory / path).read_bytes() == data for path, data in before.items()
        )
        assert (memory / "concurrent.md").read_bytes() == before[targets[0]]
        return
    assert report.counts()["updated_count"] == len(set(targets))
    assert report.counts()["duplicate_count"] == len(targets) - len(set(targets))
    assert report.counts()["manual_action_count"] == 0
    assert {write.path for write in report.writes} == set(targets)
    for path, proposal in zip(targets, report.proposals, strict=True):
        assert proposal.actual_paths == (str(memory / path),)
        published = (memory / path).read_bytes()
        assert published.count(b"\n- For ") == 1
        assert b"Updated review policy" not in published
        assert new_rule.encode() in published
        assert old_rule.encode() not in published
    for path in {"alpha.md", "beta.md"} - set(targets):
        assert (memory / path).read_bytes() == before[path]


def add_partially_failed_node(config, workflow):
    settings = yaml.safe_load(config.read_bytes())
    settings["agents"]["beta"] = settings["agents"]["alpha"].copy()
    settings["settings"]["integrations"]["invoker"]["options"]["fail_when"] = [
        {"node_id": "mixed", "provider": "beta"}
    ]
    config.write_bytes(yaml.safe_dump(settings).encode())
    graph, body = workflow_document(workflow)
    graph["nodes"].append(
        {
            "id": "mixed",
            "providers": ["alpha", "beta"],
            "mode": "parallel",
            "failure_threshold": 1,
        }
    )
    write_workflow_document(
        workflow, graph, body + "\n\n## mixed\n\nCheck staging backups.\n"
    )


@pytest.mark.parametrize("conflict", [False, True])
def test_partial_failure_does_not_split_matching_advice(
    tmp_path, monkeypatch, conflict
):
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.models import PARTIAL_VERIFICATION
    from crewplane.core.memory.sections import section_markdown

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    add_partially_failed_node(config, workflow)
    advice = "Keep two staging backups."
    for node in ("memory", "mixed"):
        (fixtures / f"{node}.md").write_bytes(advice.encode())
    memory = tmp_path / ".crewplane/memory/MEMORY.md"
    before = b"- Keep one staging backup.\n" if conflict else b"# Project memory\n"
    memory.write_bytes(before)
    execute = cli.workflow_runner.execute_workflow_run
    runs = []

    async def prepare_batch(*args, **kwargs):
        parent = await execute(*args, **kwargs)
        runs.append(parent)
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        proposals = []
        for node in ("memory", "mixed"):
            evidence = next(item for item in packet.evidence if item.node_id == node)
            context = next(value for value in packet.nodes if value.node_id == node)
            assert context.failed_invocations == (1 if node == "mixed" else 0)
            assert PARTIAL_VERIFICATION not in context.qualifications
            candidate = compatible_lesson(
                title="Staging", body=advice, evidence_ids=(evidence.evidence_id,)
            )
            if conflict and node == "mixed":
                (section,) = section_markdown(memory.name, before)
                candidate = candidate.model_copy(
                    update={
                        "comparison": LessonComparison(
                            decision="conflict",
                            section_ids=(section.identity,),
                            explanation="The backup counts differ.",
                            missing_decision="Choose the staging backup count.",
                        )
                    }
                )
            proposals.append(candidate)
        document = lesson_document(*proposals)
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
        return parent

    monkeypatch.setattr(cli.workflow_runner, "execute_workflow_run", prepare_batch)
    runner = CliRunner()
    run = runner.invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert run.exit_code == 0, run.output
    (parent,) = runs
    result = read_outcome(parent.results_dir)
    assert result.counts()["added_count"] == int(not conflict)
    assert result.counts()["manual_action_count"] == int(conflict)
    assert result.counts()["duplicate_count"] == 1
    primary, duplicate = sorted(
        result.proposals, key=lambda item: item.duplicate_of is not None
    )
    assert duplicate.duplicate_of == primary.proposal_id
    assert PARTIAL_VERIFICATION in primary.qualifications
    if conflict:
        assert memory.read_bytes() == before
    else:
        assert PARTIAL_VERIFICATION not in memory.read_text()
        assert memory.read_text().count(advice) == 1
    report = runner.invoke(
        cli.app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert report.exit_code == 0, report.output
    for output in (run.output, report.output, Path(result.summary_path).read_text()):
        assert advice in output
        assert output.count(PARTIAL_VERIFICATION) == 1
        assert ("Choose the staging backup count." in output) == conflict


@pytest.mark.parametrize("addition_first", [False, True])
@pytest.mark.parametrize("scope", ["", " Only for scheduled releases."])
def test_reflowed_partial_lesson_stays_unique_and_blocks_a_copied_update(
    tmp_path, monkeypatch, addition_first, scope
):
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.models import PARTIAL_VERIFICATION
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import replacement_decision

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    add_partially_failed_node(config, workflow)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    advice = "Keep one staging backup."
    for node in ("memory", "mixed"):
        (fixtures / f"{node}.md").write_bytes(advice.encode())
    runner = CliRunner()
    args = ["run", "--tasks", str(workflow), "--no-live", "--force"]
    runs = []
    wrapped = PARTIAL_VERIFICATION.replace(" invocation", "\ninvocation")
    for body, disposition in [
        (f"{advice} {wrapped}{scope}", "unsaved"),
        (f"{advice} {PARTIAL_VERIFICATION}{scope}", "unsaved"),
        (advice + scope, "saved"),
        (advice + scope, "duplicate"),
    ]:
        with monkeypatch.context() as patch:
            prepare_extraction_fixture(
                patch, fixtures, runs, body=body, evidence_count=2
            )
            run = runner.invoke(cli.app, args)
        assert run.exit_code == 0, run.output
        (proposal,) = read_outcome(runs[-1].results_dir).proposals
        assert PARTIAL_VERIFICATION in proposal.qualifications
        assert proposal.disposition == disposition
        if disposition == "unsaved":
            assert proposal.reason == "execution_warning_in_guidance"
            assert advice not in root.read_text()
            assert " ".join(body.split()) in " ".join(proposal.markdown.split())
            continue
        assert proposal.actual_paths == (str(root),)
        (section,) = section_markdown(root.name, root.read_bytes())
        expected = f"- {advice}{scope}"
        assert " ".join(section.markdown.split()) == expected

    copy = root.with_name("ops.md")
    copy.write_bytes(f"- {advice}{scope}\n  {PARTIAL_VERIFICATION}\n".encode())
    before = {path: path.read_bytes() for path in (root, copy)}
    revised = "Keep two staging backups."
    decision = replacement_decision(section.markdown, revised + scope)
    (fixtures / "memory.md").write_bytes(decision.encode())
    (fixtures / "mixed.md").write_bytes((revised + scope).encode())
    execute = cli.workflow_runner.execute_workflow_run

    async def prepare_batch(*args, **kwargs):
        parent = await execute(*args, **kwargs)
        runs.append(parent)
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        ids = {item.node_id: item.evidence_id for item in packet.evidence}
        update = LessonProposal(
            basis="adopted_decision",
            title="Staging backups",
            body=revised + scope,
            evidence_ids=(ids["memory"],),
            comparison=LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id=ids["memory"],
                authority_quote=decision,
            ),
        )
        addition = compatible_lesson(
            title="Backup policy",
            body=f"{revised} {wrapped}{scope}",
            evidence_ids=(ids["mixed"],),
        )
        batch = (addition, update) if addition_first else (update, addition)
        document = lesson_document(*batch)
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
        return parent

    monkeypatch.setattr(cli.workflow_runner, "execute_workflow_run", prepare_batch)
    run = runner.invoke(cli.app, args)
    assert run.exit_code == 0, run.output
    report = read_outcome(runs[-1].results_dir)
    update, addition = report.proposals[::-1] if addition_first else report.proposals
    assert update.reason == "multiple_live_copies"
    assert addition.duplicate_of == update.proposal_id
    assert not report.writes
    for path, data in before.items():
        assert path.read_bytes() == data
        assert str(path) in run.output

    search = runner.invoke(cli.app, ["memory", "search", "staging backup"])
    assert search.exit_code == 0, search.output
    recalled = " ".join(search.output.split())
    assert recalled.count(advice) == 2
    assert recalled.count(PARTIAL_VERIFICATION) == 1
    assert revised not in recalled


@pytest.mark.parametrize("update_first", [False, True])
@pytest.mark.parametrize(
    ("owned", "conflict"), [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize(
    ("new_rule", "addition_rule"),
    [
        (
            "Require three reviewers for each pull request.",
            "Require three reviewers for each pull request.",
        ),
        (
            "Require three reviewers for each pull request.",
            "Require _three_ reviewers for each pull request.",
        ),
        pytest.param(
            "Require three reviewers for each pull request.\n  ",
            "Require three reviewers for each pull request.",
            id="trailing-blank-line",
        ),
        (
            "Require `three` reviewers for each pull request.",
            "Require <code>three</code> reviewers for each pull request.",
        ),
        (
            "For each pull request:\n1. Require three reviewers.\n2. Check approval.",
            "For each pull request:\n  1. Require three reviewers.\n  2. Check approval.",
        ),
    ],
)
def test_matching_addition_cannot_bypass_replacement(
    tmp_path,
    monkeypatch,
    update_first,
    owned,
    conflict,
    new_rule,
    addition_rule,
):
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import replacement_decision

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    memory = tmp_path / ".crewplane/memory/MEMORY.md"
    old_rule = "Require one reviewer for each pull request."
    runner = CliRunner()
    args = [
        "run",
        "--tasks",
        str(workflow),
        "--config",
        str(config),
        "--no-live",
        "--force",
    ]
    completed = []
    if owned:
        with monkeypatch.context() as patch:
            prepare_extraction_fixture(patch, fixtures, completed, body=old_rule)
            result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert (
            read_outcome(completed[-1].results_dir).proposals[0].disposition == "saved"
        )
    else:
        memory.write_bytes(f"# Project memory\n\n- {old_rule}\n".encode())
    before = memory.read_bytes()
    section = next(
        item
        for item in section_markdown(memory.name, before)
        if old_rule in item.markdown
    )
    decision = replacement_decision(section.markdown, new_rule)
    (fixtures / "memory.md").write_bytes(decision.encode())
    execute = cli.workflow_runner.execute_workflow_run

    async def prepare_batch(*args, **kwargs):
        parent = await execute(*args, **kwargs)
        completed.append(parent)
        packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
        evidence = next(item for item in packet.evidence if decision in item.quote)
        addition = compatible_lesson(
            title="Add the review rule",
            body=addition_rule,
            evidence_ids=(evidence.evidence_id,),
        )
        update = addition.model_copy(
            update={
                "body": new_rule,
                "comparison": LessonComparison(
                    decision="replace",
                    section_ids=(section.identity,),
                    authority_evidence_id=evidence.evidence_id,
                    authority_quote=decision,
                ),
            }
        )
        proposals = [update, addition]
        if conflict:
            proposals.append(
                update.model_copy(
                    update={
                        "comparison": LessonComparison(
                            decision="conflict",
                            section_ids=(section.identity,),
                            explanation="The team disagrees about increasing the review requirement.",
                            missing_decision="Confirm how many reviewers are required.",
                        )
                    }
                )
            )
        document = lesson_document(
            *(proposals if update_first else reversed(proposals))
        )
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
        return parent

    monkeypatch.setattr(cli.workflow_runner, "execute_workflow_run", prepare_batch)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    report = read_outcome(completed[-1].results_dir)
    update, addition, *blocked = (
        report.proposals if update_first else report.proposals[::-1]
    )
    assert update.operation == "update"
    if conflict:
        (primary,) = blocked
        assert primary.reason == "conflicting_current_memory"
        assert primary.comparison.missing_decision in result.output
        assert addition.duplicate_of == update.duplicate_of == primary.proposal_id
        assert report.counts()["manual_action_count"] == 1
        assert report.counts()["updated_count"] == 0
        assert not report.writes
        assert memory.read_bytes() == before
        return
    assert addition.duplicate_of == update.proposal_id
    assert report.counts()["updated_count"] == int(owned)
    assert report.counts()["duplicate_count"] == 1
    assert report.counts()["manual_action_count"] == int(not owned)
    rendered = new_rule.rstrip().replace("\n", "\n  ").encode()
    assert memory.read_bytes() == (
        before.replace(old_rule.encode(), rendered) if owned else before
    )


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_repeated_tagged_lesson_preserves_line_endings(tmp_path, monkeypatch, newline):
    from crewplane.artifacts.memory.reports import read_outcome

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed, tags=("Alpha",))
    runner = CliRunner()
    args = [
        "run",
        "--tasks",
        str(workflow),
        "--config",
        str(config),
        "--no-live",
        "--force",
    ]
    first = runner.invoke(cli.app, args)
    assert first.exit_code == 0, first.output
    assert read_outcome(completed[-1].results_dir).counts()["saved_count"] == 1
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes().replace(b"\n", newline)
    canonical.write_bytes(before)

    repeated = runner.invoke(cli.app, args)

    assert repeated.exit_code == 0, repeated.output
    report = read_outcome(completed[-1].results_dir)
    assert report.counts()["duplicate_count"] == 1
    assert report.counts()["saved_count"] == report.counts()["manual_action_count"] == 0
    assert report.proposals[0].actual_paths == (str(canonical),)
    assert "already exists in project memory" in repeated.output
    assert canonical.read_bytes() == before


def test_missing_memory_provider_warns_for_recall_and_learning(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, config, workflow = learning_project(tmp_path)
    initialize_memory(
        tmp_path,
        compatible_lesson(title="Protect project paths", body="Resolve paths safely."),
    )
    data = yaml.safe_load(config.read_bytes())
    data["settings"]["memory"] = {"extractor": "removed-agent"}
    config.write_bytes(yaml.safe_dump(data).encode())

    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    (plan,) = tmp_path.glob(
        ".crewplane/execution-stages/*/preflight/execution-plan.json"
    )
    frozen = json.loads(plan.read_bytes())
    assert not frozen["memory_recall_completed"]
    assert not any(selection["rendered"] for selection in frozen["memory_selections"])
    assert "Project memory recall failed" in result.output
    receipts = list(
        tmp_path.glob(".crewplane/execution-results/*/memory-learning.json")
    )
    assert "The selected extractor is unavailable" in result.output
    assert not receipts


def test_redirected_run_omits_extractor_output_and_failure_report(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    _, config, workflow = learning_project(tmp_path)
    (tmp_path / "provider-token").write_bytes(b"test-provider-only-token")
    data = yaml.safe_load(config.read_bytes())
    data["settings"]["integrations"]["invoker"] = {"implementation": "cli"}
    data["settings"]["memory"]["extractor"] = "extractor"
    data["agents"] = {
        "alpha": {"cli_cmd": [sys.executable, "-c", "print('Checked project paths.')"]},
        "extractor": {
            "cli_cmd": [
                sys.executable,
                "-c",
                "import os, sys\nfrom pathlib import Path\nsys.stdin.read()\n"
                "print('Invalid credentials:', Path('provider-token').read_text(), "
                "os.environ['SERVICE_API_KEY'], *sys.argv[1:], file=sys.stderr)\n"
                "sys.exit(2)",
            ],
            "extra_args": [
                "--api-key=test-api-key",
                "--header",
                "Authorization: Bearer test-bearer-token",
            ],
            "environment": {"SERVICE_API_KEY": " test-service-key"},
        },
    }
    config.write_bytes(yaml.safe_dump(data).encode())

    run = CliRunner().invoke(cli.app, ["run", "--tasks", str(workflow), "--no-live"])

    assert run.exit_code == 0, run.output
    assert "Learning failed. Exit code 2." in run.output
    assert not list(
        tmp_path.glob(".crewplane/execution-results/*/memory-learning.json")
    )
    (attempt,) = tmp_path.glob(
        ".crewplane/execution-stages/*/manifests/memory/extraction.json"
    )
    parent = attempt.parents[2]
    summary = (parent / "logs/summary.md").read_text()
    assert "Learning failed" not in summary
    for secret in (
        "test-provider-only-token",
        "test-api-key",
        "test-bearer-token",
        "test-service-key",
    ):
        assert secret not in run.output + summary + attempt.read_text()


@pytest.mark.parametrize("providers", [["alpha"], ["alpha", "alpha"]])
def test_lessons_citing_individual_outputs_move_to_the_same_topic(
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
        + "".join(f"\n- Runbook {i}: Check service {i}.\n" for i in range(16)).encode()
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
        evidence_count=len(providers),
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
    assert "crewplane:topics" not in root.read_text()
    assert all(body not in root.read_text() for _, body in lessons)
    for proposal in receipt["proposals"]:
        assert proposal["actual_paths"] == [str(topic)]
        assert proposal["markdown"] in published
        sources = proposal["evidence"]
        assert [s["task_id"] for s in sources] == [
            f"alpha_executor_{i}" for i in range(len(providers))
        ]
        assert len({s["evidence_id"] for s in sources}) == len(providers)
        for source in sources:
            data = Path(source["source_locator"]).read_bytes()
            assert source["source_sha256"] == hashlib.sha256(data).hexdigest()
            assert data.decode() == " ".join(body for _, body in lessons)
            assert "excerpt" not in source
        assert "# memory Results" not in proposal["markdown"]
        assert "## Output" not in proposal["markdown"]


@pytest.mark.parametrize(
    ("root", "saved"),
    [
        (b"# Project memory #\n", True),
        ("- Verify the lease.\n".encode("utf-8-sig"), True),
        ("# Project memory\n\n- Verify the lease.\n".encode("utf-8-sig"), True),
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


def test_append_identifies_the_new_bullet_when_a_related_rule_exists(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory.publication_journal import read_journal
    from crewplane.core.memory.models import digest_payload
    from crewplane.core.memory.sections import section_markdown

    monkeypatch.chdir(tmp_path)
    fixtures, config, workflow = learning_project(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    rule = "Read the deployment guide before release."
    lesson = f"- During legacy deployment, {rule}"
    original = f"# Project memory\n\n{lesson}\n".encode()
    canonical.write_bytes(original)
    completed = []
    prepare_extraction_fixture(
        monkeypatch,
        fixtures,
        completed,
        "Deployment checks",
        rule,
        additional_lessons=(("Version checks", "Check the version before tagging."),),
    )
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )
    assert result.exit_code == 0, result.output
    (parent,) = completed
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    assert receipt["added_count"] == 2
    published = canonical.read_bytes()
    assert published.startswith(original)
    appended = section_markdown(canonical.name, published)[-2:]
    assert [s.markdown for s in appended] == [
        p["markdown"] for p in receipt["proposals"]
    ]
    (operation,) = read_journal(parent.results_dir).operations
    assert operation.section_digests == {
        p["proposal_id"]: digest_payload(s.content)
        for p, s in zip(receipt["proposals"], appended, strict=True)
    }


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
    select_candidates(monkeypatch)
    fixtures, config, workflow = learning_project(
        tmp_path, repeat=2 if complete else None
    )
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes()
    if complete:
        if "below" in title and "below" not in body:
            body += " Run Check 1 and Check 2 below."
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
            canonical.write_bytes(
                b"# Project memory\n\n- Restart only the active queue.\n"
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
        assert all(line in proposal["markdown"] for line in body.splitlines() if line)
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
            "Queue restart policy",
            "Run Check 1 _below_ before restarting.",
            "unsafe_markdown_append",
        ),
        (
            "Queue restart policy (run Check 1 __below__)",
            "Protect project paths.",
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
        "emphasized-request",
        "emphasized-request-in-title",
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
            "unsaved",
            "pending",
        ]
        report = runner.invoke(
            cli.app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert report.exit_code == 0, report.output
        assert "No new learning was run." in report.output
        assert json.loads(receipt_path.read_bytes()) == prepared
        assert "Saving is pending" in report.output
        assert prepared["proposals"][0]["reason"] == reason
        assert prepared["proposals"][1]["markdown"].encode() in canonical.read_bytes()
        return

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
    select_candidates(monkeypatch)
    fixtures, config, workflow = learning_project(tmp_path)
    observed = []
    prepare_extraction_fixture(monkeypatch, fixtures, observed)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical.write_bytes(
        b"# Project memory\n\n- Protect project paths by checking the root.\n"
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

    async def finish_parent_with_memory_disabled(*args, **kwargs):
        completed = await execute_parent(*args, **kwargs)
        observed.append(completed)
        payload = yaml.safe_load(config.read_bytes())
        payload["settings"]["memory"]["enabled"] = False
        config.write_bytes(yaml.safe_dump(payload).encode())
        if invalid_baseline:
            canonical.with_name("broken.md").write_bytes(b"\xff")
        return completed

    monkeypatch.setattr(
        cli.workflow_runner,
        "execute_workflow_run",
        finish_parent_with_memory_disabled,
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
    assert "Learning skipped because project memory is disabled" in result.output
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
            payload["settings"]["memory"]["enabled"] = False
            config.write_bytes(yaml.safe_dump(payload).encode())
        return result

    monkeypatch.setattr(MockAgentInvoker, "invoke", disable_during_extraction)
    result = CliRunner().invoke(
        cli.app, ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    )

    assert result.exit_code == 0, result.output
    assert parent_manifests(tmp_path)[0]["status"] == "succeeded"
    assert canonical.read_bytes() == before
    assert yaml.safe_load(default_config.read_bytes())["settings"]["memory"]["enabled"]
    (parent,) = observed
    receipt = json.loads((parent.results_dir / "memory-learning.json").read_bytes())
    (proposal,) = receipt["proposals"]
    assert proposal["disposition"] == "unsaved"
    assert proposal["reason"] == "learning_disabled"
    assert proposal["intended_path"] == str(canonical)
    assert "Keep protected project reads." in parent.summary_path.read_text()
    assert "Keep protected project reads." in result.output


@pytest.mark.race
@pytest.mark.parametrize("disable_before", ["copy", "remove"])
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
    topic.write_bytes(b"# Project memory\n\n- Existing procedure.\n")
    handbook = root.with_name("handbook.md")
    original_link = b"See [lesson](MEMORY.md#protected-reads).\n"
    handbook.write_bytes(original_link)
    write_extraction(fixtures, packet, tags=("Queues",))
    publish = organizer.publish_operation

    def disable_before_publication(
        fd, snapshot, operation, data, learning_enabled=None
    ):
        if operation.stage == disable_before:
            enabled["settings"]["memory"]["enabled"] = False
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
    assert handbook.read_bytes() == original_link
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
    assert "Keep protected project reads." in parent.summary_path.read_text()
    assert parent_manifests(tmp_path)[0]["status"] == (
        "failed" if failed else "succeeded"
    )


def test_each_repeat_pass_recalls_confirmed_lessons_and_reports_separately(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    select_candidates(monkeypatch)
    fixtures, config, workflow = learning_project(tmp_path, repeat=2)
    graph, body = workflow_document(workflow)
    write_workflow_document(
        workflow,
        graph,
        body.replace("Protect project paths.", "Inspect protected project reads."),
    )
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


def test_recall_keeps_bullet_qualifications_and_retains_evidence_separately(tmp_path):
    from crewplane.cli.memory.learning import learn_from_run
    from crewplane.cli.memory.preflight import search_memory
    from crewplane.core.config import MemorySettings
    from tests.helpers.memory_runtime import setup_parent, write_extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(
        fixtures,
        packet,
        body="Keep protected project reads. Only on Linux.\nUse only in the active checkout.",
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
    assert packet.evidence[0].source_sha256 not in selection.rendered
    assert (
        packet.evidence[0].source_sha256
        == outcome.proposals[0].evidence[0].source_sha256
    )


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
    assert "Learning completed. No new lessons." in result.output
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


@pytest.mark.parametrize("empty, expected", [(False, "beta"), (True, "alpha")])
def test_foreach_template_executor_precedes_later_parent_declaration(
    tmp_path, empty, expected
):
    path = copy_foreach_fixture(tmp_path)
    parent, body = workflow_document(path)
    parent["nodes"][1]["memory"] = False
    if empty:
        parent["nodes"][2]["items"] = []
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
    assert preview.default_memory_extractor == expected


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
    topic.write_text("- Existing queues: Old content.\n")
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
    target.write_text("- Protected paths: Current user policy.\n")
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
    target.write_text("- Protected paths: Current user policy.\n")
    workflow.write_bytes(before)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "Historical learning report for " + first.plan.run_key_name in result.output
    assert str(first.summary_path) in result.output
    assert str(second.results_dir / "memory-learning.json") not in result.output
