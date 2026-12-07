from __future__ import annotations

import hashlib
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest

from crewplane.core.memory.candidates import CandidateDocument, LessonProposal
from crewplane.core.memory.models import EvidenceReceipt
from crewplane.version import SCHEMA_VERSION


def sqlite_fts5_or_skip() -> ModuleType:
    sqlite = pytest.importorskip("sqlite3")
    with closing(sqlite.connect(":memory:")) as connection:
        try:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
        except sqlite.OperationalError as error:
            if str(error) != "no such module: fts5":
                raise
            pytest.skip("SQLite does not support FTS5")
    return sqlite


def lesson_document(*lessons: LessonProposal) -> CandidateDocument:
    return CandidateDocument(schema_version=SCHEMA_VERSION, lessons=lessons)


def initialize_memory(root: Path, *lessons: LessonProposal) -> Path:
    from crewplane.cli.memory.setup_project import initialize_directory

    path = initialize_directory(root)
    for index, lesson in enumerate(lessons):
        section = "\n\n".join(
            (f"## {lesson.title}", lesson.body, *lesson.qualifications)
        )
        (path.parent / f"lesson-{index}.md").write_text(
            section + "\n", encoding="utf-8"
        )
    return path


def evidence_receipt(
    text: str = "An agent said tests passed.",
    run_id: str = "run",
    node_id: str = "node",
) -> EvidenceReceipt:
    digest = hashlib.sha256(text.encode()).hexdigest()
    return EvidenceReceipt(
        evidence_id="e-source",
        kind="agent_output",
        source_locator=".crewplane/execution-results/run/node-result.md",
        source_sha256=digest,
        excerpt=text,
        excerpt_sha256=digest,
        observed_at="2026-01-01T00:00:00Z",
        captured_at="2026-01-02T00:00:00Z",
        run_id=run_id,
        node_id=node_id,
        qualifications=("Agent-reported, not captured test evidence.",),
    )


def learning_outcome(snapshot, results, title="Lesson", topic=None):
    from crewplane.core.memory.learning import (
        LearningIdentity,
        LearningOutcome,
        Proposal,
    )
    from crewplane.core.memory.models import digest_payload

    target = snapshot.project_root / ".crewplane/memory/MEMORY.md"
    return LearningOutcome(
        identity=LearningIdentity(
            run_id=title,
            artifact_key=title,
            workflow_signature="a" * 64,
            attempt_id="b" * 32,
        ),
        summary_path=str(results / "summary.md"),
        receipt_path=str(results / "memory-learning.json"),
        extraction_status="succeeded",
        extraction_reason_code="completed",
        extraction_reason="Extraction completed",
        baseline_id=snapshot.snapshot_id,
        proposals=(
            Proposal(
                proposal_id=digest_payload(title),
                title=title,
                markdown=f"## {title}\n\nKeep this complete lesson."
                + ("\n\nTopic: " + topic if topic else ""),
                qualifications=(),
                evidence=(),
                intended_path=str(target),
                topic=topic,
            ),
        ),
    )
