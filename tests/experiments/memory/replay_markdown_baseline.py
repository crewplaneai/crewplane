"""Replay the captured record scorer using its original source and runtime."""

import argparse
import asyncio
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent


def facts_for_phase(workload, phase):
    facts = workload["facts"]
    if phase != "cold":
        return facts
    state = workload["initial_state"]
    correction = state["correction"]
    return [
        {**fact, **correction} if fact["title"] == correction["title"] else fact
        for fact in facts
    ] + [state["deletion"]]


def capture_candidates(fuse_roles, titles, pools):
    def capture(*args, **kwargs):
        fused = fuse_roles(*args, **kwargs)
        for fusion in fused:
            windows = fusion.role.windows_by_id(None)
            pools[fusion.role.node_id] = sorted(
                {titles[windows[window.window_id].record_id] for window in fusion.pool}
            )
        return fused

    return capture


async def replay(workload, baseline, project):
    # Import from the frozen checkout selected by PYTHONPATH.
    from crewplane import cli
    from crewplane.cli.memory import preflight
    from crewplane.core.memory.candidates import LessonProposal
    from tests.helpers.hybrid_memory import role_for
    from tests.helpers.memory import accepted_snapshot

    source = Path(cli.__file__).resolve().parents[1]
    for name, digest in baseline["source_sha256"].items():
        if hashlib.sha256((source / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Expected frozen scorer source for {name}.")
    profile = source / "resources/memory/release-profile.json"
    if hashlib.sha256(profile.read_bytes()).hexdigest() != baseline["profile_sha256"]:
        raise ValueError("Expected the frozen release profile.")
    phases = {}
    for phase in ("cold", "changed"):
        snapshot = accepted_snapshot().model_copy(
            update={
                "records": tuple(
                    accepted_snapshot(LessonProposal.model_validate(fact)).records[0]
                    for fact in facts_for_phase(workload, phase)
                )
            }
        )
        roles = tuple(
            replace(role_for(snapshot, query["text"]), node_id=query["id"])
            for query in workload["queries"]
        )
        pools = {}
        titles = {
            record.record_id: record.revisions[0].title for record in snapshot.records
        }

        started = time.monotonic()
        with patch.object(
            preflight,
            "fuse_roles",
            capture_candidates(preflight.fuse_roles, titles, pools),
        ):
            selections = await preflight.score_roles(roles, project, started)
        phases[phase] = {"seconds": time.monotonic() - started, "outputs": []}
        for query, selection in zip(workload["queries"], selections, strict=True):
            if (
                selection.numerical_identity.model_dump(mode="json")
                != baseline["numerical_identity"]
            ):
                raise ValueError("Expected the frozen numerical identity.")
            phases[phase]["outputs"].append(
                dict(
                    query=query["id"],
                    selected=[item.revision.title for item in selection.selected],
                    rendered=selection.rendered,
                    limits=[item.reason for item in selection.limits],
                    candidates=pools[query["id"]],
                )
            )
    return phases


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset-project", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    workload_bytes = (HERE / "markdown-comparison.json").read_bytes()
    baseline = json.loads((HERE / "markdown-baseline.json").read_bytes())
    baseline["matched_replay"] = {
        "workload_sha256": hashlib.sha256(workload_bytes).hexdigest(),
        "phases": asyncio.run(
            replay(json.loads(workload_bytes), baseline, args.asset_project)
        ),
    }
    args.output.write_text(json.dumps(baseline, indent=2) + "\n")
