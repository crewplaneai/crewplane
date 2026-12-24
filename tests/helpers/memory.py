from __future__ import annotations

import hashlib
from contextlib import closing
from functools import partial
from pathlib import Path
from types import ModuleType

import pytest

from crewplane.core.memory.candidates import CandidateDocument, LessonProposal
from crewplane.core.memory.lesson_comparison import LessonComparison
from crewplane.core.memory.models import PARTIAL_VERIFICATION, EvidenceReceipt
from crewplane.version import SCHEMA_VERSION

compatible_lesson = partial(
    LessonProposal,
    basis="adopted_decision",
    comparison=LessonComparison(decision="compatible"),
)


# Authored outer marker and the columns needed for its continuation lines.
LIST_ITEM_PREFIXES = (
    ("- ", 2),
    ("* ", 2),
    ("+ ", 2),
    ("1. ", 3),
    ("2) ", 3),
    ("123456789. ", 11),
    ("1.\n   ", 3),
    ("2)\r\n   ", 3),
    ("12.  \n    ", 4),
    ("123456789)\n           ", 11),
    ("+\t\n  ", 2),
)


_CHECK = "Run `verify`."
_SCOPED = f"{_CHECK} Only on staging."
_WRAPPED = PARTIAL_VERIFICATION.replace(" invocation", "\ninvocation")

# Plain advice, historically qualified advice and whether the rule is the same.
REMINDER_CASES = (
    (_SCOPED, f"{PARTIAL_VERIFICATION} {_SCOPED}", True),
    (_SCOPED, f"{_CHECK} {PARTIAL_VERIFICATION} Only on staging.", True),
    (_SCOPED, f"{_SCOPED} {PARTIAL_VERIFICATION}", True),
    (_SCOPED, f"{_CHECK} **{_WRAPPED}** Only on staging.", True),
    (_SCOPED, f"{PARTIAL_VERIFICATION}\n\n{_SCOPED}", True),
    (
        f"{_CHECK}\n\nOnly on staging.",
        f"{_CHECK}\n\n{_WRAPPED}\n\nOnly on staging.",
        True,
    ),
    (
        "Read [policy](/guide.md). Run `verify`.",
        f"Read [policy](/guide.md). {PARTIAL_VERIFICATION} Run `verify`.",
        True,
    ),
    (_SCOPED, f"{PARTIAL_VERIFICATION}  \n{_SCOPED}", True),
    (
        f"{_CHECK}  \nOnly on staging.",
        f"{_CHECK}  \n{PARTIAL_VERIFICATION}  \nOnly on staging.",
        True,
    ),
    (
        "Run `verify` [here](/guide.md).",
        f"Run `verify` {PARTIAL_VERIFICATION} [here](/guide.md).",
        True,
    ),
    (
        _SCOPED,
        f"{_CHECK} <code>{PARTIAL_VERIFICATION}</code> Only on staging. "
        f"{PARTIAL_VERIFICATION}",
        False,
    ),
    (_SCOPED, f"{_CHECK} {PARTIAL_VERIFICATION} Only on production.", False),
    (_SCOPED, f"{_CHECK} {PARTIAL_VERIFICATION}", False),
    (_SCOPED, f"Run `verify_all`. {PARTIAL_VERIFICATION} Only on staging.", False),
    (
        "Read [policy](/guide.md).",
        f"{PARTIAL_VERIFICATION} Read [policy](/other.md).",
        False,
    ),
)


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


def replacement_decision(before: str, after: str) -> str:
    """A retained decision naming the original lesson and the complete revision."""
    current = before.removeprefix("- ").replace("\n  ", "\n")
    revised = after.removeprefix("- ").replace("\n  ", "\n")
    return f"Previous guidance was “{current}” The approved rule is now “{revised}”"


def memory_bullet(body: str, *qualifications: str) -> str:
    """Build one complete authored bullet from its advice and qualifications."""
    lines = body.splitlines()
    return "\n".join(
        [
            "- " + lines[0],
            *("  " + line if line else "" for line in lines[1:]),
            *([""] if qualifications and len(lines) > 1 else []),
            *("  " + line for line in qualifications),
        ]
    )


def write_memory_directory_variant(
    memory: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias: bool,
    spelling: str | None = None,
) -> None:
    """Use a real directory identity even when simulating a folded lookup."""
    from crewplane.architecture import safe_files_posix

    variant = memory.with_name(spelling or memory.name.upper())
    if variant.exists():
        if not alias:
            pytest.skip("Distinct directories require a case-sensitive filesystem")
        assert memory.samefile(variant)
    elif alias:
        lookup = safe_files_posix.contained_directory

        def find_directory(root, parts):
            if root.joinpath(*parts) == variant:
                return memory
            return lookup(root, parts)

        monkeypatch.setattr(safe_files_posix, "contained_directory", find_directory)
    else:
        variant.mkdir()
        assert not memory.samefile(variant)


def write_topic_case_variants(
    lower: Path, monkeypatch: pytest.MonkeyPatch, alias: bool
) -> None:
    upper = lower.with_name(lower.stem.upper() + lower.suffix)
    write_topic_variants(lower, upper, monkeypatch, alias)


def write_topic_variants(
    topic: Path, variant: Path, monkeypatch: pytest.MonkeyPatch, alias: bool
) -> None:
    """Exercise verified aliases and distinct files with identical bytes."""
    from crewplane.architecture import safe_files_posix

    topic.write_bytes(b"# Rollback\n")
    if variant.exists():
        if not alias:
            pytest.skip("Filesystem cannot store these topic spellings separately")
        assert topic.samefile(variant)
    elif alias:
        open_file = safe_files_posix.open_contained_file

        def open_variant(project, path):
            if project / path == variant:
                path = topic.relative_to(project).as_posix()
            return open_file(project, path)

        monkeypatch.setattr(safe_files_posix, "open_contained_file", open_variant)
    else:
        variant.write_bytes(topic.read_bytes())
        assert not topic.samefile(variant)


def initialize_memory(root: Path, *lessons: LessonProposal) -> Path:
    from crewplane.cli.memory.setup_project import initialize_directory

    path = initialize_directory(root)
    for index, lesson in enumerate(lessons):
        rule = f"{lesson.title}: {lesson.body}"
        section = memory_bullet(rule)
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
        task_id="alpha_executor_0",
        role="executor",
        round_num=1,
        selected=True,
        attempt=1,
        source_locator=".crewplane/execution-stages/run/node/alpha_executor_0_round1.md",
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
                markdown=memory_bullet(f"Keep this complete lesson about {title}."),
                qualifications=(),
                evidence=(),
                intended_path=str(target),
                topic=topic,
            ),
        ),
    )
