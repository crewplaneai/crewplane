"""Fixtures for genuine verified memory receipts and observed journal entries."""

import asyncio

from crewplane.artifacts.memory.reports import bind_attempt, save_outcome
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from tests.helpers.memory import learning_outcome, memory_bullet


def save_topic(root, key, topic, body=None):
    """Save a real observed proposal with the same retained proof as a workflow."""
    results = root / ".crewplane/execution-results" / key
    stages = root / ".crewplane/execution-stages" / key
    results.mkdir(parents=True)
    (stages / "manifests/memory").mkdir(parents=True)
    snapshot = capture_snapshot(root)
    pending = learning_outcome(snapshot, results, key, topic)
    if body is not None:
        proposal = pending.proposals[0].model_copy(
            update={"markdown": memory_bullet(body)}
        )
        pending = pending.model_copy(update={"proposals": (proposal,)})
    bind_attempt(stages, pending.identity)
    saved = asyncio.run(save_lessons(snapshot, pending, results))
    assert saved.proposals[0].disposition == "saved"
    save_outcome(results, saved)
    return results, saved
