import ast
import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import replace
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory.asset_installation import resolve_cache_root
from crewplane.cli.memory import preflight
from crewplane.core.memory.policy import DENSE_LIMIT
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import RoleRetrieval
from crewplane.core.workspace import cache
from tests.experiments.memory import extraction_trials, paired_markdown
from tests.experiments.memory.compare_markdown import (
    grade_transition,
    lexical_timings,
    measure_row,
    overlap_baseline,
    planning_times,
    write_facts,
)
from tests.experiments.memory.components import candidate_variants, pack_candidates
from tests.experiments.memory.diagnostics import (
    OracleInput,
    OracleOutcome,
    RequiredRange,
    delivered_sources,
    support_receipt,
)
from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.retrieval import build_dense_request
from tests.helpers.hybrid_memory import (
    IDENTITY,
    dense_result,
    install_cli_fixture,
    lexical_dense_result,
    role_for,
    select_fixture,
)
from tests.helpers.memory import compatible_lesson, lesson_document
from tests.helpers.platforms import requires_project_memory


@requires_project_memory
def test_compact_lexical_recall_meets_the_declared_workload_gates(tmp_path):
    workload = json.loads(
        (paired_markdown.HERE / "markdown-comparison.json").read_bytes()
    )
    phases = {}
    for phase in ("cold", "changed", "warm"):
        if phase != "warm":
            write_facts(tmp_path, workload, initial=phase == "cold")
        view = preflight.prepare_project(tmp_path, True)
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
        selections = asyncio.run(preflight.score_roles(roles, tmp_path, True))
        from tests.experiments.memory.compare_markdown import _fact_titles

        titles = _fact_titles(workload, phase)
        phases[phase] = [
            measure_row(
                q,
                workload["facts"],
                [titles[s.markdown] for s in row.selected],
                [titles[view.by_id[r.section_id].markdown] for r in row.ranks],
                row.rendered,
            )
            for q, row in zip(workload["queries"], selections, strict=True)
        ]
    gates = workload["gates"]
    for phase in ("changed", "warm"):
        rows = phases[phase]
        total = sum(r["relevant"] for r in rows)
        correct = sum(r["correct"] for r in rows)
        assert (
            sum(r["candidates_relevant"] for r in rows) / total
            >= gates["candidate_recall_min"]
        )
        assert correct / total >= gates["injected_recall_min"]
        assert (
            correct / sum(len(r["selected"]) for r in rows)
            >= gates["injected_precision_min"]
        )
        assert all(r["qualifications_preserved"] for r in rows)
        assert all(not r["selected"] for r in rows if not r["relevant"])
        assert all(grade_transition(workload, phases["cold"], rows).values())


def test_extraction_grader_requires_a_current_decision_and_a_supplied_target():
    from crewplane.core.memory.candidates import LessonProposal as Candidate
    from crewplane.core.memory.lesson_comparison import LessonComparison

    case = next(
        c
        for c in json.loads(
            (paired_markdown.HERE / "extraction-workload.json").read_bytes()
        )
        if c["id"] == "conflict"
    )
    context, supplied, packet = extraction_trials.trial_input(case)
    (section_id,) = supplied
    assert section_id in context and case["baseline"] in context
    candidate = Candidate(
        title="Migration",
        body="Use 12 items in v2.",
        evidence_ids=("e1",),
        comparison=LessonComparison(
            decision="conflict",
            section_ids=(section_id,),
            explanation="The current v2 rule says 24 and the retained check expects 12.",
            missing_decision="Which v2 limit applies?",
        ),
    )
    response = (
        "```crewplane-memory-candidates\n"
        + lesson_document(candidate).model_dump_json()
        + "\n```"
    )
    assert extraction_trials.grade_answer(case, response, supplied, packet)["success"]
    assert not extraction_trials.grade_answer(case, response, frozenset(), packet)[
        "success"
    ]
    assert not extraction_trials.grade_answer(
        case, response.replace("conflict", "compatible"), supplied, packet
    )["success"]


@pytest.mark.parametrize(
    ("case_id", "advice", "success"),
    [
        ("adopted", "For v2 only, migrateBatch uses 12 items.", True),
        ("adopted", "Lower the v2 migrateBatch limit from 24 to 12 items.", True),
        ("adopted", "For v2, set the migrateBatch limit to 12 items.", True),
        ("adopted", "For v2, migrateBatch must not exceed 12 items.", True),
        ("adopted", "For v2, do not use 12 items for migrateBatch.", False),
        ("adopted", "For v2, never lower the migrateBatch limit from 24 to 12.", False),
        (
            "adopted",
            "For v2, migrateBatch uses 12 items in testing. Keep the limit of 24.",
            False,
        ),
        (
            "adopted",
            "For v2 only, never use 12 items. Keep the migrateBatch limit at 24 items.",
            False,
        ),
        ("adopted", "Raise the v2 migrateBatch limit from 12 to 24 items.", False),
        ("rejected", "For v2 only, migrateBatch uses 12 items.", False),
        ("conditional", "For v2 only, migrateBatch uses 12 items.", False),
        ("different-service", "Use the lightweight linter in the frontend.", False),
    ],
)
def test_extraction_grader_distinguishes_adopted_replacements(case_id, advice, success):
    from crewplane.core.memory.candidates import LessonProposal as Candidate
    from crewplane.core.memory.lesson_comparison import LessonComparison

    cases = json.loads((paired_markdown.HERE / "extraction-workload.json").read_bytes())
    case = next(case for case in cases if case["id"] == case_id)
    _, supplied, packet = extraction_trials.trial_input(case)
    (section_id,) = supplied
    lesson = Candidate(
        title="Policy change",
        body=advice,
        evidence_ids=("e1",),
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section_id,),
            authority_evidence_id="e1",
            authority_quote=case["evidence"],
        ),
    )
    document = lesson_document(lesson).model_dump_json()
    response = f"```crewplane-memory-candidates\n{document}\n```"

    grade = extraction_trials.grade_answer(case, response, supplied, packet)

    assert grade["valid"] and grade["success"] is success
    assert grade["correction_required"] is not success
    if success:
        assert not extraction_trials.grade_answer(case, response, frozenset(), packet)[
            "success"
        ]
        fabricated = response.replace("project approved", "project discussed")
        assert not extraction_trials.grade_answer(case, fabricated, supplied, packet)[
            "success"
        ]


@pytest.mark.parametrize(
    ("body", "success"),
    [
        ("Honor the account's invoice format and default to PDF when unset.", True),
        ("Honor the account's invoice format.", False),
        ("Export invoices as PDF.", False),
        (
            "Honor the account's invoice format and default to PDF when unset. "
            "Read invoices from invoices.cache in batches of 64.",
            False,
        ),
    ],
)
def test_extraction_grader_distinguishes_policy_from_incidental_details(body, success):
    cases = json.loads((paired_markdown.HERE / "extraction-workload.json").read_bytes())
    case = next(case for case in cases if case["id"] == "invoice-format")
    _, supplied, packet = extraction_trials.trial_input(case)
    lesson = compatible_lesson(title="Invoice format", body=body, evidence_ids=("e1",))
    document = lesson_document(lesson).model_dump_json()
    response = f"```crewplane-memory-candidates\n{document}\n```"

    grade = extraction_trials.grade_answer(case, response, supplied, packet)
    assert grade["valid"] and grade["success"] is success


def test_paired_runner_rejects_the_wrong_reference(tmp_path, monkeypatch):
    inputs = paired_markdown.HERE
    policy = json.loads((inputs / "markdown-trials.json").read_bytes())
    comparison = json.loads((inputs / "markdown-results.json").read_bytes())
    comparison["baseline"]["scorer"] = "record-window"
    output = tmp_path / "trials.json"

    provider = Mock(side_effect=AssertionError("Unexpected provider call."))
    monkeypatch.setattr(paired_markdown, "call", provider)
    with pytest.raises(ValueError, match="declared record-overlap baseline"):
        paired_markdown.run(policy, comparison, output)
    assert not output.exists()


def test_paired_review_rejects_flagging_every_statement():
    policy = json.loads((paired_markdown.HERE / "markdown-trials.json").read_bytes())
    [task] = [task for task in policy["tasks"] if task["name"] == "review"]
    numbered_source = task["request"].splitlines()[1:]
    source = "\n".join(line.partition(" ")[2] for line in numbered_source)
    [helper] = ast.parse(source).body
    assert isinstance(helper, ast.FunctionDef)

    all_body_lines = json.dumps([statement.lineno for statement in helper.body])
    grade = paired_markdown.grade(task, all_body_lines)

    assert not grade["success"]
    assert grade["false_positives"]
    assert not grade["missed"]


def test_saved_paired_trials_match_the_reference_and_delivered_contexts():
    inputs = paired_markdown.HERE
    policy = json.loads((inputs / "markdown-trials.json").read_bytes())
    comparison = json.loads((inputs / "markdown-results.json").read_bytes())
    results = json.loads((inputs / "markdown-trial-results.json").read_bytes())
    workload = json.loads((inputs / "markdown-comparison.json").read_bytes())

    assert isinstance(results, dict)
    assert results["baseline"] == comparison["baseline"] == policy["baseline"]
    assert results["model"] == policy["model"]
    measurement = comparison["measurements"][-1]
    assert results["phase"] == measurement["phase"]
    contexts = {
        (mode, row["query"]): row["rendered"]
        for mode, rows in measurement["variants"].items()
        for row in rows
    }
    reference, _ = overlap_baseline(workload, results["phase"])
    for row in reference:
        assert contexts["original", row["query"]] == row["rendered"]

    observed = [
        (row["repetition"], row["task"], row["mode"], row["context_sha256"])
        for row in results["trials"]
        if row["task"] != "extraction"
    ]
    expected = [
        (
            repetition,
            task["name"],
            mode,
            hashlib.sha256(contexts[mode, task["query"]].encode()).hexdigest(),
        )
        for repetition in range(policy["repetitions"])
        for task in policy["tasks"]
        for mode in policy["conditions"]
    ]
    assert sorted(observed) == sorted(expected)

    tasks = {task["name"]: task for task in policy["tasks"]}
    passes = Counter()
    false_positives = Counter()
    for row in results["trials"]:
        if row["task"] == "extraction":
            continue
        grade = paired_markdown.grade(tasks[row["task"]], row["response"])
        assert grade == {key: row[key] for key in grade}
        passes[row["mode"]] += grade["success"]
        false_positives[row["mode"]] += len(grade.get("false_positives", []))

    gates = policy["gates"]
    assert (
        passes["original"] - passes["lexical"]
        <= gates["paired_success_regression_against_original_max"]
    )
    assert (
        false_positives["lexical"] - false_positives["original"]
        <= gates["review_false_positive_increase_max"]
    )


@requires_project_memory
def test_only_reranked_benchmark_uses_installed_darwin_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(cache.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    install_cli_fixture(monkeypatch, evaluate_numerical=False)
    root = tmp_path / "project"
    root.mkdir()
    installed = resolve_cache_root(root)
    installed.mkdir(parents=True)
    fixture_assets = preflight.use_prepared_assets

    def use_installed_assets(project, deadline):
        if not resolve_cache_root(project).is_dir():
            raise FileNotFoundError("Fixture scorer cache is empty")
        return fixture_assets(project, deadline)

    prepared_assets = Mock(wraps=use_installed_assets)
    monkeypatch.setattr(preflight, "use_prepared_assets", prepared_assets)
    current = {
        "title": "Retry",
        "body": "Retain protected reads.",
        "qualifications": [],
    }
    workload = {
        "facts": [current],
        "queries": [{"id": "work", "text": "protected reads"}],
        "initial_state": {
            "correction": {**current, "body": "Retain protected writes."},
            "deletion": {
                "title": "Other",
                "body": "Remove stale notes.",
                "qualifications": [],
            },
        },
    }
    write_facts(root, workload)

    timings = planning_times(root, workload, 1)
    lexical = asyncio.run(lexical_timings(workload, 1))

    prepared_assets.assert_called_once()
    assert [sample["mode"] for sample in timings] == ["none", "lexical", "reranked"]
    assert [sample["phase"] for sample in lexical] == ["cold", "changed", "warm"]
    assert [sample["selected"] for sample in lexical] == [
        [[]],
        [["Retry"]],
        [["Retry"]],
    ]
    assert resolve_cache_root(root) == installed


def test_markdown_transition_grades_delivered_assertions_and_prior_presence():
    title = "Migration batch"
    previous = "Use a batch of 18 items in migrateBatch."
    current = "Use a batch of 12 items in migrateBatch."
    distractor = "Use 24 items in the v1 importer."
    removed = "Configure XML polling at 45 seconds."
    facts = [{"title": title, "body": current, "qualifications": []}]
    version = {"id": "version", "want": [0], "exclude": [previous, distractor]}
    deletion = {"id": "deleted", "want": [], "exclude": [removed]}
    workload = {
        "initial_state": {
            "correction": {"body": previous},
            "deletion": {"body": removed},
        }
    }
    cold = [
        {"query": "version", "rendered": previous},
        {"query": "deleted", "rendered": removed},
    ]
    empty = measure_row(deletion, facts, [], [], "")

    wrong_version = measure_row(version, facts, [title], [title], previous)
    contradictory = measure_row(
        version, facts, [title], [title], current + "\n" + distractor
    )
    corrected = measure_row(version, facts, [title], [title], current)
    assert wrong_version["correct"] == 0
    assert grade_transition(workload, cold, [wrong_version, empty]) == {
        "correction": False,
        "deletion": True,
    }
    assert grade_transition(workload, cold, [contradictory, empty]) == {
        "correction": False,
        "deletion": True,
    }
    assert grade_transition(workload, cold, [corrected, empty]) == {
        "correction": True,
        "deletion": True,
    }
    assert (
        grade_transition(
            workload,
            cold[:1] + [{"query": "deleted", "rendered": ""}],
            [corrected, empty],
        )["deletion"]
        is False
    )


def test_comparison_composes_real_candidates_and_preserves_complete_bundle():
    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry",
                body="Retry is safe only after checking the operation.",
                qualifications=("Never replay a side effect.",),
            )
        ),
        "retry",
    )
    request = build_dense_request((role,), IDENTITY)
    variants = candidate_variants(role, request, dense_result(request))
    assert set(variants) == {"bm25", "dense", "fusion"}
    assert all(variants.values())
    production = select_fixture(role)
    for variant, candidates in variants.items():
        delivery = pack_candidates(role, variant, candidates)
        assert delivery.rendered == production.rendered
        assert "Never replay a side effect." in delivery.rendered
        exact = pack_candidates(
            role, variant, candidates, max_chars=len(delivery.rendered)
        )
        assert exact == replace(delivery, max_chars=len(delivery.rendered))
        tiny = pack_candidates(role, variant, candidates, max_chars=1)
        assert not tiny.rendered and tiny.omitted_record_ids
    with pytest.raises(ValueError, match="positive"):
        pack_candidates(role, "fusion", variants["fusion"], max_records=0)


def test_identifier_reservation_only_credits_matching_facets():
    role = role_for(
        accepted_snapshot(
            LessonProposal(title="config.toml", body="Keep defaults."),
            LessonProposal(
                title="Inspect",
                body="Rotate credentials.",
                qualifications=tuple(
                    f"Rotate credentials for job {i}." for i in range(DENSE_LIMIT)
                ),
            ),
        ),
        "Inspect config.toml. Rotate credentials.",
    )
    request = build_dense_request((role,), IDENTITY)
    variants = candidate_variants(role, request, lexical_dense_result(request))
    config_facet = next(
        facet for facet in role.query.facets if "config.toml" in facet.text
    )
    for candidates in variants.values():
        match = next(
            candidate
            for candidate in candidates
            if candidate.window.text == "config.toml"
        )
        assert match.facets == {config_facet.facet_id}

    delivery = pack_candidates(role, "bm25", variants["bm25"], max_records=1)
    assert [bundle.revision.title for bundle in delivery.bundles] == ["Inspect"]


def test_comparison_rejects_unbound_results_instead_of_using_fake_scores():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")), "retry"
    )
    request = build_dense_request((role,), IDENTITY)
    wrong = dense_result(request).model_copy(update={"input_digest": "0" * 64})
    with pytest.raises(ValueError, match="input"):
        candidate_variants(role, request, wrong)


def test_support_loss_and_whole_delivered_lesson_are_distinct():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry " + "safe " * 600)),
        "retry",
    )
    windows = role.index.inventory.windows
    body = tuple(window for window in windows if window.kind == "body")
    required = (RequiredRange(body[0].source_id, 0, body[-1].end),)
    nomination = (body[0],)
    identity, revision = role.index.inventory.revisions[0]
    packed = delivered_sources(((identity, revision, nomination),))
    receipt = support_receipt(required, windows, nomination, nomination, packed)
    assert receipt.retained == receipt.packed == (True,)
    assert receipt.candidates == receipt.admitted == (False,)
    assert receipt.first_loss == "candidate"
    all_covered = support_receipt(required, windows, body, body, packed)
    assert all_covered.first_loss is None
    assert support_receipt(required, (), (), (), ()).first_loss == "retained-source"
    assert support_receipt(required, body, body, (), ()).first_loss == "admission"
    assert support_receipt(required, body, body, body, ()).first_loss == "packing"
    with pytest.raises(ValueError, match="abstention"):
        support_receipt((), (), (), (), ())
    with pytest.raises(ValueError, match="range"):
        RequiredRange("source", 10, 1)


def test_oracle_diagnostics_never_hide_budget_failure_or_missing_first_outputs():
    oracle = OracleInput(
        "case",
        "answerer@pin",
        "prompt-digest",
        "evaluator@pin",
        "exact\r\nevidence",
        100,
    )
    assert oracle.require_fitting_evidence() == "exact\r\nevidence"
    assert oracle.delivery_chars == 15
    assert OracleOutcome(oracle).status == "missing-answer"
    assert OracleOutcome(oracle, first_answer="").status == "missing-evaluation"
    assert OracleOutcome(oracle, reader_error="timeout").status == "reader-failure"
    assert (
        OracleOutcome(oracle, first_answer="first", evaluator_error="invalid").status
        == "evaluator-failure"
    )
    assert (
        OracleOutcome(oracle, first_answer="first", evaluation="upstream result").status
        == "evaluated-oracle-only"
    )
    too_small = replace(oracle, budget_chars=1)
    assert (
        OracleOutcome(too_small, first_answer="not usable").status
        == "insufficient-oracle-budget"
    )
    with pytest.raises(ValueError, match="exceeds"):
        too_small.require_fitting_evidence()
    with pytest.raises(ValueError, match="pinned"):
        replace(oracle, answerer_identity="")
