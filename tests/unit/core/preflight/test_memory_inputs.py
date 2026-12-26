from pathlib import Path

import pytest
from rich.console import Console

from crewplane.adapters.artifacts.terminal_history import (
    FilesystemTerminalHistoryReader,
)
from crewplane.bootstrap import build_runtime_config_snapshot
from crewplane.core.memory.policy import MAX_QUERY_CHARS, MAX_QUERY_TERMS
from crewplane.core.memory.query import LEXICAL_TERM_LIMIT_REASON
from crewplane.core.preflight import (
    PreflightCompileOptions,
    PreflightWorkflowSource,
    compile_preflight_preview,
)
from crewplane.core.prompt_segments import PromptSegment, PromptSegmentRole
from crewplane.core.workflow.models import WorkflowPlan
from tests.helpers.memory import compatible_lesson
from tests.helpers.platforms import requires_workspace_support
from tests.helpers.project_memory import (
    compile_memory_workflow,
    markdown_memory,
    memory_config,
    memory_workflow,
)
from tests.helpers.terminal_results import RESULT_SOURCE_TOKEN, write_result_source
from tests.helpers.workspace_preflight import init_git_repo


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("src/retry.py", True),
        ("src/{{var:module}}.py", True),
        ("src/{{env:TOKEN}}{{var:module}}.py", False),
    ],
)
def test_hybrid_exact_identifier_uses_only_adjacent_eligible_fragments(
    tmp_path, prompt, expected
):
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow(prompt),
        markdown_memory(),
        variables={"module": "retry"},
    )
    assert not preview.has_errors(), preview.diagnostics
    query = preview.memory_selections[0].query
    path = "src/retry.py" if expected else "src/ retry.py"
    assert query.text == query.facets[0].text == f"{path} work"
    assert ("src/retry.py" in query.identifiers) is expected
    assert ("src/retry.py" in query.facets[0].identifiers) is expected


@pytest.mark.parametrize("source_location", ["absent", "project", "external"])
def test_query_contributions_preserve_order_sources_and_literal_whitespace(
    tmp_path: Path, source_location: str
) -> None:
    task = memory_workflow("execute", "review")
    task.nodes[0].prompt_segments = [
        PromptSegment(
            role=PromptSegmentRole.SHARED,
            content="Start\n{{var:goal}}{{env:TOKEN}}tail\t",
        ),
        PromptSegment(role=PromptSegmentRole.REVIEWER, content="Review{{var:goal}}."),
        PromptSegment(role=PromptSegmentRole.EXECUTOR, content="Plain\ttext\n"),
        PromptSegment(role=PromptSegmentRole.SHARED, content="{{var:goal}}"),
    ]
    source_paths = {
        "absent": {},
        "project": {"work": tmp_path / "workflows/task.md"},
        "external": {"work": tmp_path.parent / "external/task.md"},
    }
    source = PreflightWorkflowSource.from_workflow(
        task, node_source_paths=source_paths[source_location]
    )

    preview = compile_memory_workflow(
        tmp_path, source, markdown_memory(), variables={"goal": "chosen-goal"}
    )

    assert not preview.has_errors(), preview.diagnostics
    assert [selection.role for selection in preview.memory_selections] == [
        "executor",
        "reviewer",
    ]
    for selection in preview.memory_selections:
        role = selection.role
        expected = [
            ("literal", f"work:{role}:0", "Start\n"),
            ("variable", f"work:{role}:0:0", "chosen-goal"),
            ("literal", f"work:{role}:0", "tail\t"),
        ]
        if role == "reviewer":
            expected.insert(0, ("literal", "work:executor:2", "Plain\ttext\n"))
            expected.extend(
                [
                    ("literal", "work:reviewer:1", "Review"),
                    ("variable", "work:reviewer:1:0", "chosen-goal"),
                    ("literal", "work:reviewer:1", "."),
                ]
            )
        else:
            expected.append(("literal", "work:executor:2", "Plain\ttext\n"))
        expected.append(("variable", f"work:{role}:3:0", "chosen-goal"))
        expected.append(("identifier", "node", "work"))
        assert [
            (item.kind, item.source, item.text)
            for item in selection.query.contributions
        ] == expected
        assert selection.query.text == (
            "Plain\ttext\nStart\nchosen-goal tail\tReviewchosen-goal. chosen-goal work"
            if role == "reviewer"
            else "Start\nchosen-goal tail\tPlain\ttext\nchosen-goal work"
        )
        assert "workflow" not in [item.source for item in selection.query.contributions]
        (exclusion,) = selection.query.exclusions
        assert exclusion.source == f"work:{role}:0:1"
        assert exclusion.reason == "environment values are excluded"
        assert exclusion.before_contribution == (3 if role == "reviewer" else 2)


def test_review_inherits_the_complete_identifier_from_executor_static_input(tmp_path):
    (tmp_path / "variant.txt").write_bytes(b"Wire")
    workflow = memory_workflow(
        "Inspect Ledger{{file:variant.txt}}Codec. Private{{env:TOKEN}}Token.",
        "Check the result.",
    )
    memory = markdown_memory(
        compatible_lesson(
            title="LedgerWireCodec", body="Use the current binary format."
        ),
        compatible_lesson(title="LedgerCodec", body="Use the retired XML format."),
    )
    config = memory_config()
    config.settings.memory.max_records = 1
    preview = compile_memory_workflow(tmp_path, workflow, memory, config)
    assert not preview.has_errors(), preview.diagnostics
    executor, reviewer = preview.memory_selections
    for selection in (executor, reviewer):
        assert "Inspect LedgerWireCodec. Private Token." in selection.query.text
        assert "secret-context" not in selection.query.text
        assert "privatetoken" not in selection.query.identifiers
        assert any(
            item.reason == "environment values are excluded"
            for item in selection.query.exclusions
        )
        assert "ledgerwirecodec" in selection.query.identifiers
        assert "ledgercodec" not in selection.query.identifiers
        assert [
            section.markdown.removeprefix("- ").partition(":")[0]
            for section in selection.selected
        ] == ["LedgerWireCodec"]


@pytest.mark.parametrize(
    ("file_end", "prompt_suffix", "captured_end", "expected"),
    [
        ("src/", "retry.py", "srcretry.py", ()),
        ("src/", "retry.py keep.py", "srcretry.py keep.py", ("keep.py",)),
        ("src ", "retry.py", "srcretry.py", ("retry.py",)),
        ("/", "retry.py", "retry.py", ()),
        ("/", ".{{var:name}}", ".env", ()),
        ("/", ".-{{var:name}}.py", ".-env.py", ("env.py",)),
        ("./", "./retry.py", "./retry.py", ()),
        (":", "retry.py", "retry.py", ("retry.py",)),
        ("src/retry.py...", "", "src/retry.py", ("src/retry.py",)),
        ("src/retry.py.\u0301", "", "src/retry.py", ("src/retry.py",)),
        ("src/retry.py．\u0301", "", "src/retry.py", ("src/retry.py",)),
        ("src/retry.py.\u0301", "", "src/retry.py.", ("src/retry.py",)),
        ("src/retry.py.\u0301\u0300", "", "src/retry.py.\u0301", ("src/retry.py",)),
        ("src/cafe\u0301.py", "", "src/cafe", ()),
        ("src/retry.py\u0327", "", "src/retry.py", ("src/retry.py",)),
        ("src/retry.py\u0327x", "", "src/retry.py\u0327", ("src/retry.py",)),
        ("src/retry.py½x", "", "src/retry.py½", ("src/retry.py1",)),
        ("src/cafe\u0301x", "", "src/cafe\u0301", ()),
        ("src/retry.py\u0327\u0301", "", "src/retry.py\u0327", ()),
        ("by\u0327", "retry.py", "byretry.py", ("retry.py",)),
        ("by", "\u0327retry.py", "\u0327retry.py", ("retry.py",)),
        ("by", "\u0301retry.py", "\u0301retry.py", ()),
        ("by", "\u0301.retry.py", "\u0301.retry.py", ()),
        ("by", "\u0301.\u0327retry.py", "\u0301.\u0327retry.py", ("retry.py",)),
        ("\u1025", "\u102eretry.py", "\u102eretry.py", ()),
        ("\u1025", "\u102e\u1038retry.py", "\u102e\u1038retry.py", ("retry.py",)),
        (
            "by",
            "\u0301{{var:cedilla}}retry.py",
            "\u0301\u0327retry.py",
            ("retry.py",),
        ),
        ("bye\u0301", "retry.py", "byeretry.py", ()),
        pytest.param(
            " " * (3 * MAX_QUERY_CHARS + len("retry.py") - 1) + "y\u0327",
            "retry.py",
            "retry.py",
            ("retry.py",),
            id="noncomposing-trailing-mark-in-a-later-decode-chunk",
        ),
        pytest.param(
            " " * (3 * MAX_QUERY_CHARS + len("retry.py") - 1) + "e\u0301",
            "retry.py",
            "retry.py",
            (),
            id="composing-trailing-mark-in-a-later-decode-chunk",
        ),
        ("src/retry.py\u0327\u0301", "", "src/retry.py", ()),
        pytest.param(
            "src/retry.py" + "\u0327" * (4 * MAX_QUERY_CHARS) + "\u0301",
            "",
            "src/retry.py",
            (),
            id="composition-after-a-later-decode-chunk",
        ),
        pytest.param(
            "src/retry.py" + "." * (4 * MAX_QUERY_CHARS) + "\u0301",
            "",
            "src/retry.py",
            ("src/retry.py",),
            id="combining-mark-in-a-later-decode-chunk",
        ),
        pytest.param(
            "src/retry.py" + "." * (4 * MAX_QUERY_CHARS) + "cache",
            "",
            "src/retry.py",
            (),
            id="continuation-in-a-later-decode-chunk",
        ),
    ],
)
def test_hybrid_character_limit_preserves_joined_token_boundaries(
    tmp_path, file_end, prompt_suffix, captured_end, expected
):
    from crewplane.core.memory.selection import MemorySelection

    padding = " " * (MAX_QUERY_CHARS - len("work") - len(captured_end))
    (tmp_path / "prefix.txt").write_bytes((padding + file_end).encode())
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow("{{file:prefix.txt}}" + prompt_suffix),
        markdown_memory(),
        variables={"name": "env", "cedilla": "\u0327"},
    )
    assert not preview.has_errors(), preview.diagnostics
    selection = preview.memory_selections[0]
    frozen = MemorySelection.model_validate_json(selection.model_dump_json()).query

    assert (
        "".join(item.text for item in frozen.contributions if item.kind != "identifier")
        == padding + captured_end
    )
    assert frozen.examined_chars == MAX_QUERY_CHARS
    assert frozen.identifiers == (*expected, "work")
    assert frozen.identifiers_for_facets(frozen.facets) == (*expected, "work")
    if captured_end.endswith("½"):
        assert "2" not in frozen.terms
        assert all("2" not in facet.terms for facet in frozen.facets)


@pytest.mark.parametrize(
    ("token", "suffix"), [("retry.py", ""), ("½", ""), ("retry.py", "\u0301")]
)
def test_hybrid_lexical_omission_excludes_noncomposing_substitution(
    tmp_path, token, suffix
):
    from crewplane.core.memory.selection import MemorySelection

    prefix = " ".join(f"term{index}" for index in range(MAX_QUERY_TERMS - 1)) + " "
    prompt = prefix + token + "{{var:mark}}"
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow(prompt + suffix),
        markdown_memory(),
        variables={"mark": "\u0327"},
    )
    assert not preview.has_errors(), preview.diagnostics
    selection = preview.memory_selections[0]
    frozen = MemorySelection.model_validate_json(selection.model_dump_json()).query

    assert frozen.text == prefix + token + "\u0327" + suffix + " work"
    expected = [("work:executor:0", len(prefix), len(prefix) + len(token))]
    if suffix:
        expected.append(("work:executor:0", len(prompt), len(prompt + suffix)))
    assert [
        (item.source, item.start, item.end)
        for item in frozen.exclusions
        if item.reason == LEXICAL_TERM_LIMIT_REASON
    ] == expected


def test_hybrid_lexical_omission_preserves_gap_in_literal(tmp_path: Path) -> None:
    from crewplane.core.memory.selection import MemorySelection

    prefix = " ".join(f"term{index}" for index in range(MAX_QUERY_TERMS - 1)) + " "
    preview = compile_memory_workflow(
        tmp_path, memory_workflow(prefix + "y\u0327\u0301"), markdown_memory()
    )
    assert not preview.has_errors(), preview.diagnostics
    selection = preview.memory_selections[0]
    frozen = MemorySelection.model_validate_json(selection.model_dump_json()).query

    start = len(prefix)
    assert [
        (item.source, item.start, item.end)
        for item in frozen.exclusions
        if item.reason == LEXICAL_TERM_LIMIT_REASON
    ] == [
        ("work:executor:0", start, start + 1),
        ("work:executor:0", start + 2, start + 3),
    ]


@pytest.mark.parametrize(
    ("literal", "suffix", "identifier", "admitted_term", "omitted_term", "ranges"),
    [
        ("retry.", "py", "retry.py", "strasse", "py", [(0, 2)]),
        ("Straße", "Py", "strassepy", "strasse", "py", [(0, 2)]),
        ("retry.", "py\u0327\u0301", "retry.pý", "strasse", "pý", [(0, 2), (3, 4)]),
        ("retry.ᾶ", "\u0345", "retry.α\u0342ι", "α", "ι", [(0, 1)]),
        ("retry.", "α\u0342\u0345", "retry.α\u0342ι", "ι", "α", [(0, 1)]),
    ],
    ids=[
        "extension",
        "camel-case-after-casefold",
        "composed-extension",
        "casefold-suffix",
        "casefold-prefix",
    ],
)
def test_hybrid_lexical_omission_covers_only_omitted_component(
    tmp_path: Path,
    literal: str,
    suffix: str,
    identifier: str,
    admitted_term: str,
    omitted_term: str,
    ranges: list[tuple[int, int]],
) -> None:
    from crewplane.core.memory.selection import MemorySelection

    prefix = " ".join(f"term{index}" for index in range(MAX_QUERY_TERMS - 4))
    preview = compile_memory_workflow(
        tmp_path,
        memory_workflow(f"{prefix} retry {admitted_term} {literal}{{{{var:ext}}}}"),
        markdown_memory(),
        variables={"ext": suffix},
    )
    assert not preview.has_errors(), preview.diagnostics
    selection = preview.memory_selections[0]
    frozen = MemorySelection.model_validate_json(selection.model_dump_json()).query

    assert frozen == selection.query
    assert identifier in selection.query.identifiers
    assert admitted_term in selection.query.terms
    assert omitted_term not in selection.query.terms
    assert [
        (item.source, item.start, item.end)
        for item in selection.query.exclusions
        if item.reason == LEXICAL_TERM_LIMIT_REASON
    ] == [("work:executor:0:0", start, end) for start, end in ranges]


def test_query_limit_records_omitted_captured_unicode_file_text(tmp_path: Path) -> None:
    text = "a" + "界" * (2 * MAX_QUERY_CHARS)
    (tmp_path / "large.txt").write_bytes(text.encode())
    preview = compile_memory_workflow(
        tmp_path, memory_workflow("{{file:large.txt}}"), markdown_memory()
    )
    assert not preview.has_errors(), preview.diagnostics
    query = preview.memory_selections[0].query
    assert query.examined_chars == MAX_QUERY_CHARS
    assert len("".join(item.text for item in query.contributions)) == MAX_QUERY_CHARS
    assert [
        (item.start, item.end)
        for item in query.exclusions
        if item.reason == "query character limit"
    ] == [(MAX_QUERY_CHARS - len("work"), len(text))]
    assert "�" not in str(query.contributions)


@requires_workspace_support
def test_project_initial_workspace_and_input_bytes_are_frozen_but_candidate_files_are_not(
    tmp_path: Path,
) -> None:
    (tmp_path / "context.md").write_bytes(b"captured-project-file")
    (tmp_path / "request.md").write_bytes(b"captured-request-file")
    source_snapshot = init_git_repo(tmp_path)
    (tmp_path / "context.md").write_bytes(b"changed-working-copy")
    task = memory_workflow(
        "Inspect {{file:context.md}} {{request.output}}",
        "Review {{file:context.md}} {{request.output}}",
    )
    task.worktrees = WorkflowPlan.model_validate(
        {
            "name": "Workspace",
            "nodes": [],
            "worktrees": {"primary": {"kind": "worktree"}},
        }
    ).worktrees
    task.nodes[0].needs = ["request"]
    task.nodes.insert(
        0,
        WorkflowPlan.model_validate(
            {
                "name": "Input",
                "nodes": [
                    {"id": "request", "mode": "input", "source": "{{file:request.md}}"}
                ],
            }
        ).nodes[0],
    )
    config = memory_config()
    config.settings.workspace.enabled = True
    runtime = build_runtime_config_snapshot(
        config, Console(), no_live=True, project_root=tmp_path
    ).snapshot
    preview = compile_preflight_preview(
        PreflightWorkflowSource.from_workflow(task),
        config,
        runtime,
        PreflightCompileOptions(
            tmp_path,
            tmp_path / ".crewplane",
            memory_snapshot=markdown_memory(),
            workspace_source_snapshot=source_snapshot,
        ),
    )
    assert not preview.has_errors(), preview.diagnostics
    executor, reviewer = preview.memory_selections
    assert {item.text for item in executor.query.contributions} >= {
        "captured-project-file",
        "captured-request-file",
    }
    assert "captured-project-file" not in str(reviewer.query.contributions)
    assert "captured-request-file" in str(reviewer.query.contributions)
    assert "changed-working-copy" not in str(preview.memory_selections)
    assert any("runtime workspace" in item.reason for item in reviewer.query.exclusions)
    input_node = preview.nodes[0]
    assert input_node.input_workspace_file_locator_id is not None
    assert input_node.input_content_ref is None


@pytest.mark.parametrize("title", ["provider-generated-keyword", "work"])
def test_retained_provider_outputs_never_supply_query_terms_through_file_or_input(
    tmp_path: Path,
    title: str,
) -> None:
    write_result_source(tmp_path, content=b"provider-generated-keyword")
    task = memory_workflow(RESULT_SOURCE_TOKEN + " {{prior.output}}")
    task.nodes[0].needs = ["prior"]
    task.nodes.insert(
        0,
        WorkflowPlan.model_validate(
            {
                "name": "Input",
                "nodes": [
                    {"id": "prior", "mode": "input", "source": RESULT_SOURCE_TOKEN}
                ],
            }
        ).nodes[0],
    )
    config = memory_config()
    runtime = build_runtime_config_snapshot(
        config, Console(), no_live=True, project_root=tmp_path
    ).snapshot
    preview = compile_preflight_preview(
        PreflightWorkflowSource.from_workflow(task),
        config,
        runtime,
        PreflightCompileOptions(
            tmp_path,
            tmp_path / ".crewplane",
            memory_snapshot=markdown_memory(
                compatible_lesson(title=title, body="lesson")
            ),
            terminal_history_reader=FilesystemTerminalHistoryReader(
                tmp_path / ".crewplane"
            ),
        ),
    )
    assert not preview.has_errors(), preview.diagnostics
    selection = preview.memory_selections[0]
    assert [
        section.markdown.removeprefix("- ").partition(":")[0]
        for section in selection.selected
    ] == (["work"] if title == "work" else [])
    assert "provider-generated-keyword" not in str(selection.query)
    assert len(selection.query.exclusions) == 2
    assert all(
        "retained provider-generated" in item.reason
        for item in selection.query.exclusions
    )
