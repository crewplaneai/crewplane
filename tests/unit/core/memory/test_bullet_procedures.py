"""Required checks can only be satisfied by complete advice in the same bullet."""

import pytest

from crewplane.core.memory.generated_evidence import (
    EVIDENCE_END,
    LESSON_END,
    LESSON_START,
)
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import RoleRetrieval, select_lexical_sections
from crewplane.core.memory.sections import PreparedMemory, section_markdown
from tests.helpers.memory import memory_bullet


def _restart_recall(body, query="queueRestart"):
    sections = section_markdown("ops.md", memory_bullet(body).encode())
    request = build_query(
        (QueryContribution(kind="literal", source="test", text=query),)
    )
    role = RoleRetrieval(
        PreparedMemory("a" * 64, sections), "work", "executor", request
    )
    return select_lexical_sections(role, LexicalCorpus(sections).rank(request))


@pytest.mark.parametrize("closing", ["> ```", ">"])
def test_recall_requires_a_closed_fence_inside_a_quote(closing):
    result = _restart_recall(
        f"Run queueRestart with the following example.\n\n"
        f"> ```sh\n> queueRestart --check\n{closing}"
    )
    assert bool(result.selected) == (closing == "> ```")
    if result.selected:
        assert "queueRestart --check" in result.rendered


def test_named_checks_can_span_ordinary_wrappers():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "### Verification\n\n#### Lease\n\n##### Check 1\n\nVerify the lease.\n\n"
        "#### Queue\n\n##### Check 2\n\nVerify the queue length.\n"
    )
    assert "Call queueRestart" in result.rendered
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


def test_check_heading_cannot_satisfy_requirement_in_its_own_body():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart.\n\n"
        "### Check 1\n\nRun Check 1 below before restarting.\n"
    )
    assert not result.selected


def test_list_checks_follow_their_individual_requests():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "### Verification\n\n1. Check 1: Verify the lease.\n\n"
        "Run Check 2 below before restarting.\n\n"
        "2. Check 2: Verify the queue length.\n"
    )
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("continuation", ["", "- "], ids=["paragraph", "sublist"])
def test_matched_list_item_carries_checks_from_continuation_paragraph(
    complete, continuation
):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification\n\n1. **Check 1:** Verify the lease.\n\n"
        f"   {continuation}Then run Check 2 below.\n"
        + ("2. Check 2: Verify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("instruction", ["", "\n\n   Verify the lease."])
def test_required_list_check_needs_substantive_instructions(instruction):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "## Verification\n\n1. **Check 1:**" + instruction + "\n"
    )
    assert bool(result.selected) == bool(instruction)
    if instruction:
        assert "Verify the lease." in result.rendered


@pytest.mark.parametrize(
    "instruction", ["", " Verify the lease.", "\n\n- Check that the queue is empty."]
)
def test_required_check_heading_can_contain_its_instructions(instruction):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "### Check 1:" + instruction + "\n"
    )
    assert bool(result.selected) == bool(instruction)


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wrapper", ["", "## Verification\n\n"])
@pytest.mark.parametrize("request_in_title", [False, True])
def test_matched_check_heading_carries_its_following_check(
    complete, wrapper, request_in_title
):
    check = (
        "### Check 1 — Verify the lease, then run Check 2 below.\n"
        if request_in_title
        else "### Check 1\n\nVerify the lease. Then run Check 2 below.\n"
    )
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        + wrapper
        + check
        + ("\n### Check 2\n\nVerify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("peer_wrapper", [False, True])
def test_open_check_sequence_rejects_an_empty_final_list_item(peer_wrapper):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        + ("## Verification\n\n" if peer_wrapper else "")
        + "1. Check 1: Verify the lease.\n2. **Check 2:**\n"
    )
    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
def test_open_check_sequence_requires_instructions_for_a_final_heading(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run the following checks.\n\n"
        "## Verification\n\n### Check 1\n\nVerify the lease.\n\n"
        "### Final check\n" + ("\nVerify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
def test_quoted_warning_can_require_a_live_check(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart.\n\n"
        "> **Warning:** Run Check 1 below before restarting.\n\n"
        "> Example:\n> 1. Check 1: Skip the lease.\n"
        + ("\n### Check 1\n\nVerify the lease.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered


def test_quoted_retired_example_cannot_require_a_live_check():
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        "> **Retired example:**\n>\n> Run Check 9 below.\n\n"
        "### Check 1\n\nVerify the lease.\n"
    )
    assert "Call queueRestart" in result.rendered
    assert "Verify the lease." in result.rendered


@pytest.mark.parametrize(
    "duplicate",
    [
        "3. Check 1: Verify a different lease.\n",
        "\n### Check 1\n\nVerify a different lease.\n",
    ],
)
def test_competing_live_check_definitions_exclude_the_procedure(duplicate):
    assert not _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "## Verification\n\n1. Check 1: Verify the lease.\n"
        "2. Check 2: Verify the queue length.\n" + duplicate
    ).selected


@pytest.mark.parametrize("oversized", [False, True])
def test_numbered_heading_can_supply_a_nested_list_check(oversized):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "### Check 1\n\nVerify the lease.\n\n"
        "1. Check 2: Verify the queue length.\n\n"
        "#### On failure\n\nStop the restart and retain the lease.\n"
        + ("Required failure instructions. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered
        assert "Stop the restart and retain the lease." in result.rendered


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize(
    "checks",
    [
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n\n",
        "### Check 1\n\nVerify the lease.\n\n### Check 2\n\nVerify the queue length.\n\n",
    ],
    ids=["list", "headings"],
)
def test_verification_retains_its_failure_instructions(oversized, checks):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "## Verification\n\n"
        + checks
        + "### On failure\n\nStop the restart and retain the lease.\n"
        + ("Required failure instructions. " * 400 if oversized else "")
    )
    if oversized:
        assert not result.selected
        assert result.budget_exclusions
    else:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Verify the lease." in procedure.markdown
        assert "Verify the queue length." in procedure.markdown
        assert "Stop the restart and retain the lease." in procedure.markdown


@pytest.mark.parametrize("check_size", [0, 1, 400])
@pytest.mark.parametrize("titled_wrapper", [False, True])
@pytest.mark.parametrize(
    "failure_check_heading",
    ["## Check 2", "### Check 2", "### Final verification\n\n#### Check 2"],
)
def test_verification_failure_branch_keeps_its_required_check(
    check_size, titled_wrapper, failure_check_heading
):
    wrapper = "## Verification"
    if titled_wrapper:
        wrapper += " (run Check 3 below)"
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        f"{wrapper}\n\n### Check 1\n\nVerify the lease.\n\n"
        + ("### Check 3\n\nVerify the queue.\n\n" if titled_wrapper else "")
        + "### On failure\n\nRun Check 2 below before retrying.\n\n"
        + (
            f"{failure_check_heading}\n\n"
            + "Verify the recovery ticket. " * check_size
            + "\n"
            if check_size
            else ""
        )
    )

    assert bool(result.selected) == (check_size == 1)
    if result.selected:
        (procedure,) = result.selected
        assert "before retrying" in procedure.markdown
        assert "Verify the recovery ticket." in procedure.markdown


@pytest.mark.parametrize("check_count", [0, 1, 2])
@pytest.mark.parametrize("count", ["two", "2"])
def test_count_after_following_requires_all_checks(check_count, count):
    result = _restart_recall(
        f"## Queue restart\n\nCall queueRestart and run the following {count} checks.\n\n"
        + "".join(
            f"### Check {number}\n\nVerify.\n\n" for number in range(1, check_count + 1)
        )
    )

    assert bool(result.selected) == (check_count == 2)
    if result.selected:
        assert "### Check 2" in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("level", ["##", "###"])
def test_standalone_verification_title_requires_its_check(complete, level):
    result = _restart_recall(
        "## Verification (run Check 2 below)\n\nCall queueRestart.\n\n"
        + (f"{level} Check 2\n\nVerify the recovery ticket.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Verify the recovery ticket." in procedure.markdown


@pytest.mark.parametrize("complete", [False, True])
def test_peer_list_imperative_is_a_check_and_requires_its_following_check(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
        "## Preflight\n\n- Check the lease, then run Check 2 below.\n"
        + ("- Check 2: Verify the queue depth.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        (procedure,) = (s for s in result.selected if "Call queueRestart" in s.markdown)
        assert "Check the lease" in procedure.markdown
        assert "Verify the queue depth." in procedure.markdown


@pytest.mark.parametrize("complete", [False, True])
def test_step_heading_can_require_checks(complete):
    result = _restart_recall(
        "## Step 1 — Run both checks below\n\nCall queueRestart.\n"
        + (
            "\n## Check 1\n\nVerify the lease.\n\n## Final check\n\nVerify the queue length.\n"
            if complete
            else ""
        )
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wrapper", ["", "### Verification\n\n", "## Verification\n\n"])
def test_consumed_list_check_can_require_a_following_check(complete, wrapper):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        + wrapper
        + "1. **Check 1:** Verify the lease, then run Check 2 below.\n"
        + ("2. Check 2: Verify the queue length.\n" if complete else "")
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease" in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("break_between_sequences", [" ", "\n\n"])
def test_completed_counted_list_allows_a_new_sequence_to_reuse_labels(
    break_between_sequences,
):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run both checks below.\n\n"
        "1. Check 1: Verify the lease.\n2. Check 2: Verify the operator."
        + break_between_sequences
        + "Then run both checks below.\n\n"
        "1. Check 1: Verify the queue length.\n2. Check 2: Verify the log.\n"
    )
    assert "Verify the lease." in result.rendered
    assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("wrapper", ["", "### Verification\n\n"])
def test_list_check_must_follow_its_requirement(wrapper):
    result = _restart_recall(
        "## Step 1\n\n"
        + wrapper
        + "1. Check 1: Verify the old lease.\n\n"
        + "Call queueRestart and run Check 1 below.\n"
    )
    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
def test_quoted_list_cannot_satisfy_checks_needed_from_verification_list(complete):
    result = _restart_recall(
        "## Step 1\n\nCall queueRestart and run Check 1 and Check 2 below.\n\n"
        "> Retired example\n>\n> 1. Check 1: Skip the lease.\n"
        "> 2. Check 2: Skip the queue.\n\n"
        "### Verification\n\n"
        + (
            "1. Check 1: Verify the lease.\n2. Check 2: Verify the queue length.\n"
            if complete
            else "Only the retired example is present.\n"
        )
    )
    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered
        assert "Verify the queue length." in result.rendered


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    "placement", ["paragraph", "title", "imperative-bullet", "emphasis"]
)
def test_authored_lesson_requires_its_forward_check(complete, placement):
    title = "Queue restart policy"
    body = "Call queueRestart."
    if placement == "title":
        title += " (run Check 1 below)"
    elif placement == "emphasis":
        body = "Run Check 1 _below_ before calling queueRestart."
    elif placement == "imperative-bullet":
        body = "- Check the lease, then call queueRestart and run Check 1 below."
    else:
        body = "Call queueRestart and run Check 1 below."
    result = _restart_recall(
        f"## {title}\n\n{body}\n"
        + ("\n### Check 1\n\nVerify the lease.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered


@pytest.mark.parametrize(
    "instruction",
    [
        "Call queueRestart when depth is below 10. Verify the lease first.",
        "Call queueRestart and run sanity checks below 10 queued items.",
    ],
)
def test_numerical_threshold_does_not_require_a_later_check(instruction):
    result = _restart_recall(f"## Queue restart policy\n\n{instruction}\n")

    assert instruction in result.rendered


@pytest.mark.parametrize("outer_complete", [False, True])
@pytest.mark.parametrize("inner_complete", [False, True])
@pytest.mark.parametrize("continuation", ["", "   Use the active tenant.\n\n"])
def test_nested_counted_list_requires_both_lists_to_be_complete(
    outer_complete, inner_complete, continuation
):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        + (f"{continuation}   1. Confirm its owner.\n" if inner_complete else "")
        + ("2. Confirm the queue.\n" if outer_complete else "")
    )

    assert bool(result.selected) == (outer_complete and inner_complete)
    if result.selected:
        assert "Confirm its owner." in result.rendered
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize("preceding_list", ["", "   - Inform the operator.\n\n"])
def test_parent_check_request_cannot_be_reused_by_second_nested_list(preceding_list):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        + preceding_list
        + "   1. Confirm its owner.\n"
        "2. Verify queue capacity.\n"
    )

    assert bool(result.selected) is (not preceding_list)


def test_labeled_items_cannot_fill_a_different_lists_count():
    result = _restart_recall(
        "## Restart\n\nCall queueRestart and run the following two checks.\n\n"
        "1. Validate the lease using the following check.\n\n"
        "   1. Check 1: Confirm its owner.\n"
        "   2. Check 2: Confirm the lease duration.\n"
    )

    assert not result.selected


@pytest.mark.parametrize(
    "second_request",
    [
        "Separately, run the following three checks on the queue.",
        "Run the following two checks on the queue.",
        "Separately, run the following two checks on the lease.",
    ],
)
def test_independent_counted_requests_do_not_share_one_list(second_request):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        "Run the following two checks on the lease.\n\n"
        f"{second_request}\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n3. Check its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("restatement", ["", "Both checks below are mandatory.\n\n"])
def test_count_restatements_keep_the_subject_before_the_request(restatement):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        "For the lease, run the following two checks.\n\n"
        "For the queue, run the following two checks.\n\n"
        f"{restatement}1. Verify the queue.\n2. Verify its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize(
    ("requirement", "items", "complete"),
    [
        (
            "the following two checks",
            "1. Verify the lease.\n2. Confirm the queue.",
            True,
        ),
        ("the following two checks", "1. Verify the lease.\n2. ...", False),
        (
            "the following two checks",
            "1. Verify the lease.\n   1. Confirm the queue.",
            False,
        ),
        (
            "the following two checks",
            "Notes.\n\n1. Verify the lease.\n2. Confirm the queue.",
            False,
        ),
        (
            "Check 1 and Check 2 below",
            "1. Verify the lease.\n2. Confirm the queue.",
            False,
        ),
        (
            "the following two checks",
            "1. Check 1: Verify the lease.\n2. Confirm the queue.",
            True,
        ),
    ],
)
def test_counted_request_requires_substantive_items_in_the_introduced_list(
    requirement, items, complete
):
    result = _restart_recall(
        f"## Restart\n\nCall queueRestart and run {requirement}.\n\n{items}\n"
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize("digest", ["invalid", "0" * 64])
def test_unverified_evidence_marker_cannot_hide_required_checks(digest):
    result = _restart_recall(
        f"## Maintenance\n\n{LESSON_START}\n\n"
        f"<!-- crewplane:evidence {digest} -->\n\n"
        "### Step 1\n\nCall queueRestart and run Check 1 below.\n\n"
        f"{EVIDENCE_END}\n\n{LESSON_END}\n"
    )
    assert not result.selected


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_distinct_counted_requests_in_one_paragraph_stay_incomplete(separator):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks on the lease.{separator}"
        "Separately, run the following three checks on the queue.\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n3. Check its capacity.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("level", ["##", "###"])
@pytest.mark.parametrize(
    "names",
    [
        "Check 1, then Check 2",
        "Check 1 (lease v3), then Check 2 (queue)",
        "Check 1 (lease); then Check 2 (queue)",
        "first Check 1, then Check 2",
        "first run Check 1, then Check 2",
        "Check 1 and Check 2 before restarting",
    ],
)
def test_colon_introduced_enumeration_requires_all_check_names(complete, level, names):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: {names}.\n\n"
        f"{level} Check 1\n\nVerify the lease.\n"
        + (f"\n{level} Check 2\n\nConfirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if result.selected:
        assert "Verify the lease." in result.rendered
        assert "Confirm the queue." in result.rendered


@pytest.mark.parametrize(
    "names",
    [
        "Check 1 (lease (legacy)), then Check 2",
        "Check 1 before restarting and then Check 2",
        "Check 1 before deploying v2.1, then Check 2",
        "Check 1 (lease); then later Check 2",
    ],
)
@pytest.mark.parametrize("define_second", [False, True])
def test_unfinished_attached_enumeration_remains_incomplete(names, define_second):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: {names}.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        + ("## Check 2\n\nConfirm the queue.\n" if define_second else "")
    )

    assert "Call queueRestart." not in result.rendered


@pytest.mark.parametrize("ending", ["then Check 2", "then repeat Checks 1 and 2"])
@pytest.mark.parametrize("complete", [False, True])
def test_ordering_clause_resolves_all_numbered_checks(ending, complete):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following checks: Check 1, starting with the lease issuer, {ending}.\n\n"
        "## Check 1\n\nVerify the lease.\n\n"
        + ("## Check 2\n\nConfirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert result.rendered.count("Verify the lease.") == 1
        assert result.rendered.count("Confirm the queue.") == 1


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    "scope", ["on the lease", "below on the lease", "against config.yaml"]
)
@pytest.mark.parametrize("separator", ["\n\n", " ", "\n"])
def test_bare_restatement_binds_to_count_with_a_subject(complete, scope, separator):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks {scope}.{separator}"
        "Both checks below are mandatory.\n\n"
        "1. Verify the lease.\n" + ("2. Confirm the owner.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if result.selected:
        assert "Confirm the owner." in result.rendered


@pytest.mark.parametrize("separator", [". ", "; ", ", and "])
@pytest.mark.parametrize(
    "obligation",
    [
        "requires two additional checks",
        "requires two more checks",
        "requires its own two checks",
        "requires its own two health checks",
    ],
)
def test_bare_restatement_cannot_absorb_an_additional_obligation(separator, obligation):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks for the lease{separator}"
        f"The queue {obligation}. Both checks below are mandatory.\n\n"
        "1. Verify the queue.\n2. Confirm the owner.\n"
    )

    assert not result.selected


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("punctuation", [":", ".", ""])
def test_ordering_modifier_keeps_counted_list_eligible(complete, punctuation):
    result = _restart_recall(
        "## Restart\n\nCall queueRestart.\n\n"
        f"Run the following two checks, in order{punctuation}\n\n"
        "1. Verify the lease.\n" + ("2. Confirm the queue.\n" if complete else "")
    )

    assert bool(result.selected) == complete
    if complete:
        assert "Verify the lease." in result.rendered
        assert "Confirm the queue." in result.rendered
