"""End-to-end mock extraction, durable advice and concurrent publication acceptance."""

import asyncio
import shutil
from pathlib import Path

import pytest

from crewplane.artifacts.memory.index import cache_path, prepare_memory
from crewplane.artifacts.memory.lesson_publication import prepare_publication
from crewplane.artifacts.memory.reports import bind_attempt, read_outcome
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from crewplane.cli.memory import learning, learning_report
from tests.helpers.memory import compatible_lesson, learning_outcome, lesson_document
from tests.helpers.memory_runtime import setup_parent, write_extraction
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


LESSONS = (
    (
        "Extractor exit codes",
        "Include the subprocess exit code when the extractor fails and its error classifier also raises.",
    ),
    (
        "Redacting extractor errors",
        "Check the original subprocess output before displaying an extractor error. If truncation may have exposed part of a credential, show only the exit code. Redact credentials before displaying a complete diagnostic.",
    ),
    (
        "Review consensus",
        "When a review loop continues after exhausting its rounds, report the unresolved review alongside the workflow outcome. Attribute test results to the executor unless direct results are available.",
    ),
)


@pytest.mark.parametrize("rounds", [1, 30])
def test_design_lessons_remain_useful_after_audit_deletion_and_index_rebuild(
    tmp_path, rounds
):
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path,
        evidence_link="\n".join(
            f"Review round {n}: accepted all three guidance changes."
            for n in range(rounds)
        ),
    )
    document = lesson_document(
        *(
            compatible_lesson(
                title=title, body=body, evidence_ids=(packet.evidence[0].evidence_id,)
            )
            for title, body in LESSONS
        )
    )
    (fixtures / "extract.md").write_text(
        "```crewplane-memory-candidates\n" + document.model_dump_json() + "\n```"
    )
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    assert outcome.counts()["added_count"] == 3
    assert read_outcome(parent.results_dir) == outcome
    terminal = console.file.getvalue().partition("## Project memory\n\n")[2]
    assert console.file.getvalue().count("## Project memory") == 1
    summary = parent.summary_path.read_text()
    for title, body in LESSONS:
        assert f"- {body}" in terminal and f"- {body}" in summary
        assert f"### {title}" not in terminal and f"### {title}" not in summary
    assert "### Added" not in terminal and "### Added" not in summary
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    text = canonical.read_text()
    saved_bullets = "\n\n".join(p.markdown for p in outcome.proposals)
    assert (
        saved_bullets in text and saved_bullets in terminal and saved_bullets in summary
    )
    assert len(text) < 1200 and len(terminal) < 1500
    assert "Review round" not in terminal and "Review round" not in text
    assert "Source hash" not in summary and "Evidence:" not in text
    assert "Review round 0" in packet.evidence[0].excerpt
    assert "Review round 0" not in outcome.model_dump_json()
    assert all(p.evidence == (packet.evidence[0].binding(),) for p in outcome.proposals)
    assert parent.outcome == "succeeded"
    shutil.rmtree(parent.results_dir)
    shutil.rmtree(parent.stages_dir)
    cache_path(tmp_path, True).unlink(missing_ok=True)
    permissions = tmp_path / ".crewplane/memory-state/permissions.json"
    before = permissions.read_bytes()
    rebuilt = prepare_memory(capture_snapshot(tmp_path), True)
    assert permissions.read_bytes() == before
    permissions.unlink()
    cache_path(tmp_path, True).unlink()
    assert prepare_memory(capture_snapshot(tmp_path), True).sections == rebuilt.sections
    assert not permissions.exists()
    assert all(
        any(body in section.content for section in rebuilt.sections)
        for _, body in LESSONS
    )
    canonical.write_text(
        text.replace(LESSONS[0][1], "Retain only the reviewed replacement rule.")
    )
    cache_path(tmp_path, True).unlink(missing_ok=True)
    edited = prepare_memory(capture_snapshot(tmp_path), True)
    assert not any(LESSONS[0][1] in section.content for section in edited.sections)
    canonical.write_text("# Project memory\n")
    cache_path(tmp_path, True).unlink(missing_ok=True)
    deleted = prepare_memory(capture_snapshot(tmp_path), True)
    assert not any(
        body in section.content for _, body in LESSONS for section in deleted.sections
    )


@pytest.mark.race
@pytest.mark.parametrize(
    "equivalent", [False, True], ids=["new-policy-needs-review", "already-applied"]
)
def test_concurrent_learner_preserves_the_original_proposal(
    tmp_path, monkeypatch, equivalent
):
    authority = 'Replace "On this release, run the advisory-lock suite nightly." with "On this release, run the advisory-lock suite on every pull request.".'
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=authority
    )
    document = write_extraction(
        fixtures,
        packet,
        title="Scheduling advisory-lock tests",
        body="On this release, run the advisory-lock suite on every pull request.",
    )
    candidate = document.lessons[0]
    extract = learning.execute_extraction
    calls = []

    async def competing_write(*args):
        calls.append(args[-1])
        assert len(calls) == 1
        result = await extract(*args)
        baseline = capture_snapshot(tmp_path)
        key = "other-confirmed-learner"
        results = tmp_path / ".crewplane/execution-results" / key
        stages = tmp_path / ".crewplane/execution-stages" / key
        results.mkdir()
        (stages / "manifests/memory").mkdir(parents=True)
        (stages / "logs").mkdir()
        summary = stages / "logs/summary.md"
        summary.write_text("# Other completed workflow\n")
        other = learning_outcome(baseline, results, title=key)
        markdown = (
            ("- " + candidate.body)
            if equivalent
            else "- On this release, run the advisory-lock suite nightly."
        )
        other = other.model_copy(
            update={
                "summary_path": str(summary),
                "proposals": (
                    other.proposals[0].model_copy(
                        update={"title": candidate.title, "markdown": markdown}
                    ),
                ),
            }
        )
        bind_attempt(stages, other.identity)
        other = learning_report.prepare_delivery(
            stages, results, prepare_publication(baseline, other).outcome, console
        )
        other = await save_lessons(baseline, other, results)
        # Save the genuine observed receipt without emitting another user report.
        from crewplane.artifacts.memory.reports import save_outcome

        save_outcome(results, other.model_copy(update={"report_status": "finalized"}))
        return result

    monkeypatch.setattr(learning, "execute_extraction", competing_write)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    assert parent.outcome == "succeeded"
    assert read_outcome(parent.results_dir) == outcome
    assert len(calls) == 1
    (proposal,) = outcome.proposals
    if equivalent:
        assert proposal.disposition == "duplicate"
        assert outcome.counts()["saved_count"] == 0
    else:
        assert (proposal.disposition, proposal.reason) == ("unsaved", "source_changed")
        assert proposal.markdown == "- " + candidate.body
        assert proposal.markdown in parent.summary_path.read_text()
        assert "nightly." in Path(proposal.intended_path).read_text()
    assert console.file.getvalue().count("## Project memory") == 1
