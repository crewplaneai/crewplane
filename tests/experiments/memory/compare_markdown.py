"""Compare frozen record recall and Markdown retrieval against the declared workload."""

import argparse
import asyncio
import hashlib
import json
import statistics
import subprocess
import tempfile
import time
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from crewplane.artifacts.memory.index import keyword_rankings
from crewplane.cli.memory import preflight
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import (
    RoleRetrieval,
    select_lexical_sections,
    select_sections,
)
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.preflight.source import PreflightWorkflowSource
from tests.helpers.memory import memory_bullet
from tests.helpers.project_memory import memory_config, memory_workflow

from . import overlap_query, overlap_reference
from .record_reference.candidates import LessonProposal
from .record_reference.fixtures import accepted_snapshot
from .record_reference.models import MemoryRecord, MemorySnapshot
from .replay_markdown_baseline import facts_for_phase

HERE = Path(__file__).parent
BASE_COMMIT = "876347bedceb127cc740ef0f4bfcc042e7f28be3"
MODES = ("original", "none", "curated", "lexical", "hybrid", "reranked")


def measure_row(query, facts, titles, candidates, rendered, budget=0):
    expected = {facts[i]["title"]: facts[i]["body"] for i in query["want"]}
    selected = set(titles)
    correct = sum(
        title in selected and body in rendered for title, body in expected.items()
    )
    return dict(
        query=query["id"],
        selected=titles,
        relevant=len(expected),
        correct=correct,
        wrong=len(selected) - correct,
        candidates_relevant=len(set(expected).intersection(candidates))
        if candidates is not None
        else None,
        characters=len(rendered),
        budget_exclusions=budget,
        rendered=rendered,
        assertions_met=correct == len(expected)
        and not any(value in rendered for value in query.get("exclude", ())),
        qualifications_preserved=all(
            q in rendered
            for fact in facts
            if fact["title"] in selected
            for q in fact["qualifications"]
        ),
    )


def _accepted_fact(fact) -> MemoryRecord:
    (record,) = accepted_snapshot(LessonProposal.model_validate(fact)).records
    (revision,) = record.revisions
    # Keep the original identifiers' shape while making ties and rendering repeatable.
    record_id = "m-" + hashlib.sha256(revision.title.encode()).hexdigest()[:32]
    revision_id = "r-" + revision.content_digest[:32]
    return record.model_copy(
        update={
            "record_id": record_id,
            "revisions": (revision.model_copy(update={"revision_id": revision_id}),),
            "accepted_revision": revision_id,
        }
    )


def overlap_baseline(workload, phase):
    snapshot = MemorySnapshot(
        records=tuple(_accepted_fact(fact) for fact in facts_for_phase(workload, phase))
    )
    titles = {
        record.record_id: record.revisions[0].title for record in snapshot.records
    }
    started = time.monotonic()
    selections = [
        overlap_reference.select_memory(
            snapshot,
            query["id"],
            "executor",
            overlap_query.build_query(
                (
                    overlap_query.QueryContribution(
                        kind="literal", source="task", text=query["text"]
                    ),
                )
            ),
            max_records=workload["budget"]["sections"],
            max_chars=workload["budget"]["characters"],
        )
        for query in workload["queries"]
    ]
    elapsed = time.monotonic() - started
    rows = []
    for query, selection in zip(workload["queries"], selections, strict=True):
        selected = [item.revision.title for item in selection.selected]
        excluded = [
            titles[record_id]
            for reason in selection.omissions
            if (record_id := reason.partition(": ")[0]) in titles
        ]
        rows.append(
            measure_row(
                query,
                workload["facts"],
                selected,
                selected + excluded,
                selection.rendered,
                len(excluded),
            )
        )
    return rows, elapsed


def hybrid_selection(role: RoleRetrieval, reranked: MemorySelection) -> MemorySelection:
    ranks = tuple(
        rank.model_copy(update={"rerank_omission": None, "rerank_cap_excluded": None})
        for rank in reranked.ranks
    )
    return select_sections(
        role,
        ranks,
        tuple(rank.section_id for rank in ranks),
        "hybrid",
        reranked.numerical_identity,
    )


async def measure(root, workload, phase):
    facts = workload["facts"]
    title_for = fact_titles(workload, phase)
    started = time.monotonic()
    view = preflight.prepare_project(root, True)
    prepare = time.monotonic() - started
    roles = tuple(
        RoleRetrieval(
            view,
            q["id"],
            "executor",
            build_query(
                (QueryContribution(kind="literal", source="task", text=q["text"]),)
            ),
            max_records=workload["budget"]["sections"],
            max_chars=workload["budget"]["characters"],
        )
        for q in workload["queries"]
    )
    stages = {}
    dense, rerank = preflight.score_dense, preflight.score_rerank

    async def time_dense(request, assets, remaining):
        begin = time.monotonic()
        result = await dense(request, assets, remaining)
        stages.update(
            dense=time.monotonic() - begin,
            encoded=len(result.encoded),
            reused=len(request.reuse),
            numerical=result.diagnostics.model_dump(mode="json"),
        )
        return result

    async def time_rerank(request, assets, remaining):
        begin = time.monotonic()
        result = await rerank(request, assets, remaining)
        stages["rerank"] = time.monotonic() - begin
        return result

    with (
        patch.object(preflight, "score_dense", time_dense),
        patch.object(preflight, "score_rerank", time_rerank),
    ):
        selections = await preflight.score_roles(
            roles, root, True, evaluate_numerical=True
        )
    if any(s.retrieval_mode != "hybrid_reranked" for s in selections):
        raise ValueError(
            "This comparison requires the verified numerical installation."
        )
    elapsed = time.monotonic() - started
    begin = time.monotonic()
    _, lexical = keyword_rankings(root, view, {r.node_id: r.query for r in roles})
    stages["keyword_search"] = time.monotonic() - begin
    variants = {mode: [] for mode in MODES}
    variants["original"], stages["original_overlap_search"] = overlap_baseline(
        workload, phase
    )
    begin = time.monotonic()
    curated = facts[:2]
    curated_titles = [f["title"] for f in curated]
    curated_text = "\n".join(
        " ".join((f["title"], f["body"], *f["qualifications"])) for f in curated
    )
    for query, role, selection in zip(
        workload["queries"], roles, selections, strict=True
    ):
        keyword = select_lexical_sections(role, lexical[role.node_id])
        fused = hybrid_selection(role, selection)
        for mode, delivery in (
            ("lexical", keyword),
            ("hybrid", fused),
            ("reranked", selection),
        ):
            variants[mode].append(
                measure_row(
                    query,
                    facts,
                    [title_for[s.markdown] for s in delivery.selected],
                    [
                        title_for[view.by_id[r.section_id].markdown]
                        for r in delivery.ranks
                    ],
                    delivery.rendered,
                    len(delivery.budget_exclusions),
                )
            )
        variants["none"].append(measure_row(query, facts, [], [], ""))
        variants["curated"].append(
            measure_row(query, facts, curated_titles, curated_titles, curated_text)
        )
    stages["render_and_measure"] = time.monotonic() - begin
    return dict(
        phase=phase, prepare=prepare, total=elapsed, stages=stages, variants=variants
    )


def planning_times(root, workload, repetitions):
    workflow = memory_workflow(workload["queries"][0]["text"])
    workflow.nodes = [
        workflow.nodes[0].model_copy(
            update={
                "id": query["id"],
                "prompt_segments": memory_workflow(query["text"])
                .nodes[0]
                .prompt_segments,
            }
        )
        for query in workload["queries"]
    ]
    config = memory_config()
    samples = []
    for repeat in range(repetitions):
        for mode in ("none", "lexical", "reranked"):
            source = PreflightWorkflowSource.from_workflow(
                workflow.model_copy(update={"memory": mode != "none"})
            )
            environment = (
                patch.object(
                    preflight,
                    "score_roles",
                    new=partial(preflight.score_roles, evaluate_numerical=True),
                )
                if mode == "reranked"
                else nullcontext()
            )
            with environment:
                started = time.monotonic()
                preview = compile_workflow_preview(
                    config,
                    source,
                    Console(),
                    True,
                    "read_only",
                    root,
                    workspace_real_execution=True,
                )
                elapsed = time.monotonic() - started
            if preview.has_errors():
                raise ValueError(str(preview.diagnostics))
            actual = {s.retrieval_mode for s in preview.memory_selections}
            expected = (
                {"lexical"}
                if mode == "lexical"
                else {"hybrid_reranked"}
                if mode == "reranked"
                else set()
            )
            if actual != expected:
                raise ValueError(f"Expected {mode} planning, observed {actual}")
            samples.append(dict(repeat=repeat, mode=mode, seconds=elapsed))
    return samples


def _fact_markdown(fact):
    return memory_bullet(f"{fact['title']}. {fact['body']}", *fact["qualifications"])


def fact_titles(workload: dict[str, object], phase: str) -> dict[str, str]:
    return {
        _fact_markdown(fact): fact["title"] for fact in facts_for_phase(workload, phase)
    }


def write_facts(root, workload, initial=False):
    target = initialize_directory(root)
    facts = facts_for_phase(workload, "cold" if initial else "changed")
    target.write_text(
        "\n\n".join(_fact_markdown(fact) for fact in facts) + "\n",
        encoding="utf-8",
    )
    return target


def grade_transition(workload, cold_rows, current_rows):
    cold = {row["query"]: row["rendered"] for row in cold_rows}
    current = {row["query"]: row for row in current_rows}
    state = workload["initial_state"]
    return dict(
        correction=(
            state["correction"]["body"] in cold["version"]
            and current["version"]["assertions_met"]
        ),
        deletion=(
            state["deletion"]["body"] in cold["deleted"]
            and current["deleted"]["assertions_met"]
            and not current["deleted"]["selected"]
        ),
    )


async def lexical_timings(workload, repetitions):
    samples = []
    with tempfile.TemporaryDirectory(
        prefix="crewplane-lexical-evaluation-"
    ) as directory:
        for repeat in range(repetitions):
            root = Path(directory) / str(repeat)
            root.mkdir()
            write_facts(root, workload, initial=True)
            for phase in ("cold", "changed", "warm"):
                if phase == "changed":
                    write_facts(root, workload)
                title_for = fact_titles(workload, phase)
                started = time.monotonic()
                view = preflight.prepare_project(root, True)
                prepared = time.monotonic()
                roles = tuple(
                    RoleRetrieval(
                        view,
                        q["id"],
                        "executor",
                        build_query(
                            (
                                QueryContribution(
                                    kind="literal", source="task", text=q["text"]
                                ),
                            )
                        ),
                    )
                    for q in workload["queries"]
                )
                selections = await preflight.score_roles(roles, root, True)
                elapsed = time.monotonic() - started
                if any(s.retrieval_mode != "lexical" for s in selections):
                    raise ValueError(
                        "Expected the standard installation's lexical selection."
                    )
                samples.append(
                    dict(
                        repeat=repeat,
                        phase=phase,
                        prepare=prepared - started,
                        total=elapsed,
                        selected=[
                            [title_for[s.markdown] for s in row.selected]
                            for row in selections
                        ],
                    )
                )
    return samples


async def compare(workload, repeats):
    # Only the full benchmark needs POSIX peak RSS counters.
    import resource

    if repeats < 3:
        raise ValueError(
            "Use at least three measurements for cold, changed and warm preparation."
        )
    measurements = []
    with tempfile.TemporaryDirectory(prefix="crewplane-compare-") as directory:
        root = Path(directory)
        write_facts(root, workload, initial=True)
        for index in range(repeats):
            if index == 1:
                write_facts(root, workload)
            phase = "cold" if index == 0 else "changed" if index == 1 else "warm"
            measurements.append(await measure(root, workload, phase))
        passages = sorted(
            {
                row["rendered"]
                for sample in measurements
                for rows in sample["variants"].values()
                for row in rows
            }
        )
        async with preflight.use_prepared_assets(
            root, time.monotonic() + 300
        ) as assets:
            script = "import json,sys; from tokenizers import Tokenizer; t=Tokenizer.from_file(sys.argv[1]); print(json.dumps([len(e.ids) for e in t.encode_batch(json.load(sys.stdin),add_special_tokens=False)]))"
            result = subprocess.run(
                [
                    assets.interpreter,
                    "-I",
                    "-B",
                    "-c",
                    script,
                    assets.root / "encoder/tokenizer.json",
                ],
                input=json.dumps(passages),
                text=True,
                check=True,
                capture_output=True,
                timeout=60,
            )
        counts = dict(zip(passages, json.loads(result.stdout), strict=True))
        planning = await asyncio.to_thread(planning_times, root, workload, 3)
    transitions = {
        mode: {
            phase: grade_transition(
                workload, measurements[0]["variants"][mode], sample["variants"][mode]
            )
            for phase, sample in (
                ("changed", measurements[1]),
                ("warm", measurements[-1]),
            )
        }
        for mode in MODES
    }
    for sample in measurements:
        for mode, rows in sample["variants"].items():
            for row in rows:
                row["encoder_tokens"] = counts[row["rendered"]]
                if sample is not measurements[-1] and not (
                    mode == "original" and sample["phase"] in {"cold", "changed"}
                ):
                    del row["rendered"]
    metrics = {}
    for mode, rows in measurements[-1]["variants"].items():
        correct = sum(r["correct"] for r in rows)
        labels = sum(r["relevant"] for r in rows)
        metrics[mode] = dict(
            candidate_recall=sum(r["candidates_relevant"] for r in rows) / labels
            if all(r["candidates_relevant"] is not None for r in rows)
            else None,
            precision=correct / max(1, sum(len(r["selected"]) for r in rows)),
            recall=correct / labels,
            irrelevant_injection=sum(
                bool(r["selected"]) for r in rows if not r["relevant"]
            ),
            correct_version=all(
                r["assertions_met"] for r in rows if r["query"] == "version"
            ),
            qualifications=all(r["qualifications_preserved"] for r in rows),
        )
    warm = [s["total"] for s in measurements if s["phase"] == "warm"]
    return dict(
        baseline=dict(base_commit=BASE_COMMIT, scorer="record-overlap"),
        metrics=metrics,
        transitions=transitions,
        warm_plan_seconds=planning,
        lexical_phases=await lexical_timings(workload, repeats),
        measurements=measurements,
        warm_p50_seconds=statistics.median(warm),
        warm_p95_seconds=statistics.quantiles(warm, n=20, method="inclusive")[-1]
        if len(warm) > 1
        else warm[0],
        peak_host_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        peak_child_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    workload = json.loads((HERE / "markdown-comparison.json").read_bytes())
    args.output.write_text(
        json.dumps(asyncio.run(compare(workload, args.repeats)), indent=2) + "\n"
    )
