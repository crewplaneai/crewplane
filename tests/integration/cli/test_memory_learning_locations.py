import asyncio

import pytest
from typer.testing import CliRunner

from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.reports import (
    JOURNAL,
    REPORT_LIMIT,
    read_outcome,
)
from crewplane.cli.app import app
from crewplane.cli.memory import learning
from tests.helpers.memory import write_topic_case_variants
from tests.helpers.memory_runtime import setup_parent, write_extraction
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("filing", [False, True], ids=["duplicate-only", "filing"])
def test_duplicate_keeps_verified_topic_link_alias(tmp_path, monkeypatch, filing):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    memory = tmp_path / ".crewplane/memory"
    checks = memory / "checks.md"
    write_topic_case_variants(checks, monkeypatch, True)
    policy = memory / "policy.md"
    original = b"- Read [policy](checks.md#rollback).\n"
    policy.write_bytes(original)
    document = write_extraction(
        fixtures, packet, body="Read [policy](../memory/CHECKS.md#rollback)."
    )
    if filing:
        addition = document.lessons[0].model_copy(
            update={"title": "Logs", "body": "Inspect the logs.", "tags": ("Checks",)}
        )
        document = document.model_copy(
            update={"lessons": (*document.lessons, addition)}
        )
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    if filing:
        proposal, saved = report.proposals
        assert report.organization_status == "succeeded"
        assert saved.disposition == "saved"
        assert saved.actual_paths == (str(checks),)
        assert b"Inspect the logs." in checks.read_bytes()
    else:
        (proposal,) = report.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(policy),)
    assert read_outcome(parent.results_dir).proposals == report.proposals
    for visible in (console.file.getvalue(), parent.summary_path.read_text()):
        if filing:
            assert "1 already present" in visible
        else:
            assert "already exists in project memory" in visible
        assert f"Proposed lesson matches guidance in {policy}" in visible
    assert policy.read_bytes() == original


@pytest.mark.parametrize("removed", [False, True], ids=["intact", "removed"])
def test_paraphrased_duplicate_keeps_only_the_verified_location(
    tmp_path, monkeypatch, removed
):
    from crewplane.artifacts.memory.publication_locations import (
        verify_report_locations,
    )
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown

    config, parent, packet, fixtures, console = setup_parent(
        tmp_path,
        evidence_link="Two reviewers confirmed the merge approval requirement.",
    )
    policy = tmp_path / ".crewplane/memory/policy.md"
    policy.write_bytes(b"- Approvals: Two reviewers must approve before merge.\n")
    (section,) = section_markdown(policy.name, policy.read_bytes())
    write_extraction(
        fixtures,
        packet,
        title="Review gates",
        body="Merge only after two approvals.",
        comparison=LessonComparison(
            decision="equivalent", section_ids=(section.identity,)
        ),
    )

    if removed:
        extract = learning.execute_extraction

        async def remove_matching_lesson(*args):
            result = await extract(*args)
            policy.unlink()
            return result

        monkeypatch.setattr(learning, "execute_extraction", remove_matching_lesson)
    report = asyncio.run(learning.learn_from_run(config, parent, console))
    (duplicate,) = read_outcome(parent.results_dir).proposals
    assert duplicate.disposition == "duplicate"
    assert duplicate.actual_paths == (() if removed else (str(policy),))
    for visible in (console.file.getvalue(), parent.summary_path.read_text()):
        assert "Merge only after two approvals." in visible
        if removed:
            assert "location unconfirmed" in visible.lower()
            assert "already exists in project memory" not in visible
            assert str(policy) not in visible
        else:
            assert "already exists in project memory" in visible
            assert str(policy) in visible

    if not removed:
        policy.write_bytes(b"- Approvals: One reviewer can approve.\n")
        assert verify_report_locations(tmp_path, report).proposals[0].actual_paths == ()


def test_nested_replacement_duplicate_retains_its_verified_location(tmp_path):
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown

    config, parent, packet, fixtures, console = setup_parent(
        tmp_path,
        evidence_link="The release team requires reading the guide before release.",
    )
    path = tmp_path / ".crewplane/memory/topics/release.md"
    path.parent.mkdir()
    existing = b"- Read the [guide](guide.md).\n"
    path.write_bytes(existing)
    path.with_name("guide.md").write_bytes(b"# Release guide\n")
    (section,) = section_markdown("topics/release.md", existing)
    evidence = packet.evidence[0]
    write_extraction(
        fixtures,
        packet,
        title="Release checks",
        body="Read the [guide](guide.md).",
        comparison=LessonComparison(
            decision="replace",
            section_ids=(section.identity,),
            authority_evidence_id=evidence.evidence_id,
            authority_quote=evidence.quote,
        ),
    )

    outcome = asyncio.run(learning.learn_from_run(config, parent, console))

    (proposal,) = outcome.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(path),)
    assert read_outcome(parent.results_dir) == outcome
    assert path.read_bytes() == existing
    assert f"[guide](<{path.with_name('guide.md')}>)" in console.file.getvalue()
    assert (
        "[guide](<../../../memory/topics/guide.md>)" in parent.summary_path.read_text()
    )


def test_prepared_summary_over_byte_limit_cannot_authorize_a_save(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    original = canonical.read_bytes()
    summary = parent.summary_path.read_bytes() + b"\n"
    fill = REPORT_LIMIT - 1 - len(summary)
    summary += "é".encode() * (fill // 2) + b"x" * (fill % 2)
    parent.summary_path.write_bytes(summary)

    outcome = asyncio.run(learning.learn_from_run(config, parent, console))

    assert canonical.read_bytes() == original
    assert parent.summary_path.read_bytes() == summary
    assert not (parent.results_dir / JOURNAL).exists()
    assert outcome.summary_delivery == "failed"
    assert "summary preparation" in outcome.delivery_errors
    receipt = read_outcome(parent.results_dir)
    assert receipt.proposals[0].disposition == "unsaved"
    assert receipt.proposals[0].reason == "report_persistence_failed"
    assert "Keep protected project reads." in receipt.proposals[0].markdown


def test_oversized_prepared_receipt_cannot_authorize_an_independent_save(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory import reports
    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import lesson_document

    config, parent, packet, fixtures, console = setup_parent(
        tmp_path,
        evidence_link="Replace the manually curated guidance on release checks.",
    )
    monkeypatch.setattr(reports, "REPORT_LIMIT", 20 * 1024)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    original = b"- Manual policy: " + b"Manually curated guidance. " * 200 + b"\n"
    canonical.write_bytes(original)
    (section,) = section_markdown(canonical.name, original)
    (addition,) = write_extraction(fixtures, packet).lessons
    authority = packet.evidence[0]
    comparison = LessonComparison(
        decision="replace",
        section_ids=(section.identity,),
        authority_evidence_id=authority.evidence_id,
        authority_quote=authority.quote,
    )
    replacements = tuple(
        addition.model_copy(
            update={
                "title": "Manual policy",
                "body": f"Require {count} release checks.",
                "comparison": comparison,
            }
        )
        for count in range(1, 5)
    )
    document = lesson_document(*replacements, addition)
    (fixtures / "extract.md").write_bytes(
        b"```crewplane-memory-candidates\n"
        + document.model_dump_json().encode()
        + b"\n```"
    )

    outcome = asyncio.run(learning.learn_from_run(config, parent, console))

    assert canonical.read_bytes() == original
    assert not (parent.results_dir / JOURNAL).exists()
    assert read_outcome(parent.results_dir) is None
    assert outcome.proposals[-1].reason == "report_persistence_failed"
    assert "receipt preparation" in outcome.delivery_errors
    summary = parent.summary_path.read_text()
    assert "Keep protected project reads." in summary
    assert summary.count(section.markdown) == 1


@pytest.mark.race
@pytest.mark.parametrize("restore_canonical", [False, True])
@pytest.mark.parametrize("invalid_topic", [False, True])
def test_duplicate_only_pass_verifies_root_spelling_after_case_only_rename(
    tmp_path, monkeypatch, restore_canonical, invalid_topic
):
    from crewplane.cli.memory.setup_project import initialize_directory

    initialize_directory(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    source, destination = (
        (alias, canonical) if restore_canonical else (canonical, alias)
    )
    if restore_canonical:
        _rename_root(canonical, alias)
    body = "Use [protected reads](#checks)."
    original = f"- {body}\n".encode()
    source.write_bytes(original)
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": body}
    )
    document = document.model_copy(update={"lessons": (duplicate,)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction

    async def rename_during_extraction(*args):
        _rename_root(source, destination)
        if invalid_topic:
            destination.with_name("unrelated.md").write_bytes(b"\xff")
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", rename_during_extraction)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    (proposal,) = report.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(destination),)
    assert report.counts()["manual_action_count"] == 0
    assert "already exists in project memory" in console.file.getvalue()
    assert read_outcome(parent.results_dir).proposals == report.proposals
    assert destination.read_bytes() == original
    assert {path.name for path in canonical.parent.glob("*.md")} == (
        {destination.name, "unrelated.md"} if invalid_topic else {destination.name}
    )
    assert not (parent.results_dir / JOURNAL).exists()


@pytest.mark.parametrize(
    "publication",
    ["none", "append", "organize", pytest.param("partial", marks=pytest.mark.race)],
)
@pytest.mark.parametrize(
    ("root_name", "link_name"),
    [
        pytest.param("memory.md", "MeMoRy.md", id="lowercase"),
        pytest.param("MEMORY.md", "MeMoRy.md", id="uppercase"),
        pytest.param("MEMORY.md", "MEMORY.md", id="exact"),
    ],
)
def test_fresh_pass_recognizes_topic_duplicate_after_root_rename(
    tmp_path, monkeypatch, publication, root_name, link_name
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = root.with_name("memory.md")
    if root_name != link_name and not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    root.write_bytes(b"# Project memory\n\n- Inspect the queue logs.\n")
    _rename_root(root, alias)
    observed = root.with_name(root_name)
    if observed == root:
        _rename_root(alias, root)
    topic = root.with_name("queues.md")
    topic.write_bytes(
        f"- Use [protected reads]({link_name}#project-memory).\n".encode()
    )
    document = write_extraction(
        fixtures, packet, tags=("Queues",) if publication == "organize" else ()
    )
    duplicate = document.lessons[0].model_copy(
        update={
            "title": "Existing reads",
            "body": "Use [protected reads](#project-memory).",
        }
    )
    lessons = (
        (duplicate,)
        if publication in {"none", "partial"}
        else (*document.lessons, duplicate)
    )
    document = document.model_copy(update={"lessons": lessons})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    if publication == "partial":
        extract = learning.execute_extraction

        async def invalidate_unrelated_file(*args):
            root.with_name("unrelated.md").write_bytes(b"\xff")
            return await extract(*args)

        monkeypatch.setattr(learning, "execute_extraction", invalidate_unrelated_file)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    assert report.proposals[-1].disposition == "duplicate"
    assert report.proposals[-1].actual_paths == (str(topic),)
    assert report.counts()["manual_action_count"] == 0
    if publication in {"append", "organize"}:
        assert report.proposals[0].disposition == "saved"
        assert report.proposals[0].actual_paths == (
            str(topic if publication == "organize" else observed),
        )
    assert read_outcome(parent.results_dir).proposals == report.proposals


@pytest.mark.race
@pytest.mark.parametrize("invalid_topic", [False, True])
@pytest.mark.parametrize("rename_directory", [False, True])
def test_duplicate_only_pass_verifies_observed_topic_spelling(
    tmp_path, monkeypatch, invalid_topic, rename_directory
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory"
    (root / "topics").mkdir()
    if not (root / "Topics").is_dir():
        pytest.skip("The test volume uses case-sensitive names.")
    topic = root / "topics/queues.md"
    original = b"- Use protected reads.\n"
    topic.write_bytes(original)
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use protected reads."}
    )
    document = document.model_copy(update={"lessons": (duplicate,)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction
    destination = (
        root / "Topics/queues.md" if rename_directory else topic.with_name("Queues.md")
    )

    async def rename_during_extraction(*args):
        if rename_directory:
            _rename_root(topic.parent, destination.parent)
        else:
            _rename_root(topic, destination)
        if invalid_topic:
            (root / "unrelated.md").write_bytes(b"\xff")
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", rename_during_extraction)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    (proposal,) = report.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(destination),)
    assert read_outcome(parent.results_dir).proposals == report.proposals
    assert destination.read_bytes() == original


@pytest.mark.race
@pytest.mark.parametrize("interrupt", [False, True], ids=["live", "recover"])
def test_renamed_append_retains_saved_and_stationary_duplicate_locations(
    tmp_path, monkeypatch, interrupt
):
    from crewplane.artifacts.memory import writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    canonical.write_bytes(b"# Project memory\n\n- Record queue health.\n")
    topic = canonical.with_name("queues.md")
    topic_before = b"- Use [protected reads](MEMORY.md#project-memory).\n"
    topic.write_bytes(topic_before)
    document = write_extraction(fixtures, packet, tags=("Queues",))
    duplicate = document.lessons[0].model_copy(
        update={
            "title": "Existing reads",
            "body": "Use [protected reads](#project-memory).",
            "tags": (),
        }
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    write_journal = writer.write_journal

    def rename_after_append(results, journal):
        write_journal(results, journal)
        if journal.operations[0].observed:
            _rename_root(canonical, alias)
            with alias.open("ab") as stream:
                stream.write(b"\n")
            if interrupt:
                raise RuntimeError("interrupted after root rename")

    monkeypatch.setattr(writer, "write_journal", rename_after_append)
    if interrupt:
        with pytest.raises(RuntimeError, match="interrupted after root rename"):
            asyncio.run(learning.learn_from_run(config, parent, console))
        receipt_path = parent.results_dir / "memory-learning.json"
        receipt_before = receipt_path.read_bytes()
        summary_before = parent.summary_path.read_bytes()
        canonical_before = alias.read_bytes()
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(
            app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert result.exit_code == 0, result.output
        assert "Saving is pending" in result.output
        assert receipt_path.read_bytes() == receipt_before
        assert parent.summary_path.read_bytes() == summary_before
        assert alias.read_bytes() == canonical_before
        assert topic.read_bytes() == topic_before
        report = read_outcome(parent.results_dir)
        assert report.report_status == "prepared"
        assert report.proposals[0].disposition == "pending"
        return
    report = asyncio.run(learning.learn_from_run(config, parent, console))
    assert report.organization_status == "deferred"
    assert f"Saved in {alias}" in console.file.getvalue()

    report = read_outcome(parent.results_dir)
    assert report.report_status == "finalized"
    saved, existing = report.proposals
    assert saved.disposition == "saved"
    assert saved.actual_paths == (str(alias),)
    assert saved.markdown in alias.read_text()
    assert existing.disposition == "duplicate"
    assert existing.actual_paths == (str(topic),)
    assert report.counts()["manual_action_count"] == 0
    assert topic.read_bytes() == topic_before


@pytest.mark.parametrize("organize", [False, True])
def test_fresh_learning_uses_the_existing_root_spelling(
    tmp_path, monkeypatch, organize
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    body = "Use [protected reads](#checks)."
    original = f"- {body}\n".encode()
    canonical.write_bytes(original)
    _rename_root(canonical, alias)
    topic = alias.with_name("queues.md")
    if organize:
        topic.write_bytes(b"- Existing queues: Old content.\n")
    document = write_extraction(fixtures, packet, tags=("Queues",) if organize else ())
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": body, "tags": ()}
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    asyncio.run(learning.learn_from_run(config, parent, console))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    report = read_outcome(parent.results_dir)
    saved, existing = report.proposals
    assert report.counts()["manual_action_count"] == 0
    assert saved.disposition == "saved"
    assert saved.intended_path == str(alias)
    destination = topic if organize else alias
    assert saved.actual_paths == (str(destination),)
    assert saved.markdown in destination.read_text()
    assert existing.disposition == "duplicate"
    assert existing.actual_paths == (str(alias),)
    assert alias.read_bytes().startswith(original)
    assert not any(entry.name == canonical.name for entry in alias.parent.iterdir())
    assert read_journal(parent.results_dir).operations[0].path == alias.name


def _rename_root(source, destination):
    intermediate = source.with_name("rename.tmp")
    source.rename(intermediate)
    intermediate.rename(destination)
