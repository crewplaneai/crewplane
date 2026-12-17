from pathlib import Path
from unittest.mock import patch

from crewplane.artifacts.memory import publication_locations
from crewplane.artifacts.memory.publication_journal import Operation
from crewplane.artifacts.memory.publication_locations import (
    PublicationLocations,
    publication_sources,
)
from crewplane.artifacts.memory.snapshot import SourceFile, SourceSnapshot
from crewplane.core.memory.learning import Proposal
from crewplane.core.memory.project import MEMORY_ROOT


def test_complete_sources_distinguish_spellings_and_confirmed_absence(tmp_path):
    topic = SourceFile("Queue.md", b"Queue", "1" * 64, (10, 20))
    changed = SourceFile("Queue.md", b"Changed", "2" * 64, (10, 20))
    current = SourceSnapshot(tmp_path, ("checkout",), (10, 11), (topic,))
    paths = ("queue.md", "QUEUE.md", "Queue.MD", "queue.md", "unknown.md")
    inspected = {"queue.md": topic, "QUEUE.md": None, "Queue.MD": changed}

    with patch.object(
        publication_locations, "read_source_files", return_value=inspected
    ) as read:
        sources = publication_sources(
            tmp_path, current.checkout, current.directory, paths, current
        )

    read.assert_called_once_with(
        tmp_path,
        current.checkout,
        current.directory,
        ("queue.md", "QUEUE.md", "Queue.MD", "MEMORY.md", "memory.md"),
    )
    assert sources.complete
    assert sources.aliases == {"queue.md": "Queue.md"}
    assert sources.files == {"Queue.md": topic, "QUEUE.md": None}
    absent = Operation(
        path="QUEUE.md", before=None, after="3" * 64, proposals=(), stage="append"
    )
    unknown = absent.model_copy(update={"path": "Queue.MD"})
    assert sources.matches_original(absent)
    assert not sources.matches_original(unknown)


def test_fallback_sources_use_observed_paths_without_claiming_a_complete_capture(
    tmp_path,
):
    topic = SourceFile("Queue.md", b"Queue", "1" * 64, (10, 20))
    project = tmp_path / "working-tree"
    checkout, directory = ("checkout",), (10, 11)
    paths = ("queue.md", "gone.md", "queue.md", "unknown.md")
    inspected = {"queue.md": topic, "gone.md": None}

    with (
        patch.object(publication_locations, "capture_snapshot", side_effect=ValueError),
        patch.object(
            publication_locations, "read_source_files", return_value=inspected
        ) as read,
    ):
        sources = publication_sources(project, checkout, directory, paths)

    read.assert_called_once_with(
        project,
        checkout,
        directory,
        ("queue.md", "gone.md", "unknown.md", "MEMORY.md", "memory.md"),
        include_root_aliases=True,
    )
    assert not sources.complete
    assert sources.memory_root == project / MEMORY_ROOT
    assert sources.aliases == {"queue.md": "Queue.md"}
    assert sources.files == {"Queue.md": topic, "gone.md": None}
    moved = Operation(
        path="original.md",
        before=None,
        after=topic.sha256,
        proposals=(),
        stage="append",
        observed=True,
    )
    assert sources.confirmed_append(moved) is None


def test_only_eligible_duplicates_lose_an_unverifiable_recorded_path(tmp_path: Path):
    root = tmp_path / MEMORY_ROOT
    proposal = Proposal(
        proposal_id="1" * 64,
        title="Queue",
        markdown="## Queue\n\nWait for the lease.",
        qualifications=(),
        evidence=(),
        intended_path=str(root / "MEMORY.md"),
        actual_paths=(str(tmp_path / "outside.md"),),
        disposition="duplicate",
    )
    verifier = PublicationLocations(root, {})
    referred = proposal.model_copy(update={"duplicate_of": "2" * 64})
    pending = proposal.model_copy(update={"disposition": "pending"})
    no_location = proposal.model_copy(update={"actual_paths": ()})

    assert verifier.verify(proposal).actual_paths == ()
    assert verifier.verify(referred) is referred
    assert verifier.verify(pending) is pending
    assert verifier.verify(no_location) is no_location
