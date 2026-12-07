"""Validated per-run learning data shared by saving, recovery and reporting."""

import hashlib
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from .candidates import CandidateDocument
from .generated_evidence import (
    EVIDENCE_END,
    LESSON_END,
    LESSON_START,
    verified_lesson_topic,
    without_generated_evidence,
)
from .heading_tokens import visible_heading
from .markdown import (
    MAX_EXPANDED_SECTION_BYTES,
    ReferenceDefinition,
    bounded_markdown_parser,
    markdown_lines,
    parse_markdown,
    reference_bindings,
    reference_definitions,
    reference_labels,
    reference_target,
)
from .markdown_delivery import evidence_destination, inline_evidence_links
from .markdown_meaning import markdown_meaning
from .markdown_uri import markdown_link_destination
from .models import Digest, EvidenceReceipt, FrozenModel, digest_payload
from .packets import EvidencePacket
from .project import MEMORY_ROOT, MEMORY_TITLE
from .section_scope import lesson_spans, without_project_title
from .sections import MarkdownSection
from .settings import MemorySettings

_LESSON_QUOTE_CHARS = 2_000
_SHORTENED = "\n\nExcerpt shortened."
# Leave room for generated delimiters, the source heading and the recall header.
_LESSON_CONTENT_CHARS = MemorySettings().max_chars - 512


class LearningIdentity(FrozenModel):
    run_id: str = Field(min_length=1)
    artifact_key: str = Field(min_length=1)
    workflow_signature: Digest
    attempt_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Proposal(FrozenModel):
    proposal_id: Digest
    title: str
    markdown: str
    qualifications: tuple[str, ...]
    evidence: tuple[EvidenceReceipt, ...]
    intended_path: str
    actual_paths: tuple[str, ...] = ()
    topic: str | None = None
    disposition: Literal[
        "pending", "duplicate", "saved", "unsaved", "save_unconfirmed"
    ] = "pending"
    reason: str = ""
    duplicate_of: Digest | None = None

    @property
    def current_location_unconfirmed(self) -> bool:
        return (
            self.disposition == "saved"
            and self.reason == "current_location_unconfirmed"
        )

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if len(self.markdown.encode()) > 32 * 1024 or not self.markdown.strip():
            raise ValueError(
                "Complete extracted lesson exceeds the Markdown byte limit or is empty."
            )
        if (
            self.disposition == "saved"
            and bool(self.actual_paths) == self.current_location_unconfirmed
        ):
            raise ValueError(
                "A confirmed save requires a location or an unconfirmed current location."
            )
        if self.duplicate_of is not None and self.disposition != "duplicate":
            raise ValueError("Only duplicates can refer to an earlier proposal.")
        return self


class LearningOutcome(FrozenModel):
    identity: LearningIdentity
    summary_path: str
    receipt_path: str
    extraction_status: Literal["skipped", "succeeded", "failed"]
    extraction_reason_code: str
    extraction_reason: str
    child_artifact: str | None = None
    baseline_id: Digest | None = None
    proposals: tuple[Proposal, ...] = Field(default=(), max_length=5)
    organization_status: Literal[
        "not_needed", "succeeded", "deferred", "failed", "unconfirmed"
    ] = "not_needed"
    organization_reason: str = ""
    index_status: Literal["deferred", "current", "lexical_fallback", "failed"] = (
        "deferred"
    )
    report_status: Literal["prepared", "finalized", "partial", "failed"] = "prepared"
    receipt_delivery: Literal["pending", "prepared", "finalized", "failed"] = "pending"
    summary_delivery: Literal["pending", "prepared", "finalized", "failed"] = "pending"
    prepared_copies: tuple[Literal["receipt", "summary", "terminal"], ...] = ()
    delivery_errors: tuple[str, ...] = ()
    delivery_revision: int = Field(default=0, ge=0)
    terminal_delivery: Literal["unavailable", "emitted", "failed"] = "unavailable"

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.extraction_status != "succeeded" and self.proposals:
            raise ValueError("Incomplete extraction cannot publish proposals.")
        if self.report_status != "prepared" and any(
            p.disposition == "pending" for p in self.proposals
        ):
            raise ValueError("A final report cannot contain pending proposals.")
        earlier: set[str] = set()
        for proposal in self.proposals:
            if proposal.proposal_id in earlier:
                raise ValueError("Duplicate proposal identity.")
            if (
                proposal.duplicate_of is not None
                and proposal.duplicate_of not in earlier
            ):
                raise ValueError("A duplicate must refer to an earlier proposal.")
            earlier.add(proposal.proposal_id)
        return self

    def with_duplicate_locations(self) -> Self:
        saved = {
            p.proposal_id: p.actual_paths
            for p in self.proposals
            if p.disposition == "saved"
        }
        return self.model_copy(
            update={
                "proposals": tuple(
                    p.model_copy(update={"actual_paths": saved.get(p.duplicate_of, ())})
                    if p.duplicate_of is not None
                    else p
                    for p in self.proposals
                )
            }
        )

    def counts(self) -> dict[str, int | str | None]:
        states = [p.disposition for p in self.proposals]
        saved, unsaved, uncertain, duplicates = (
            states.count(state)
            for state in ("saved", "unsaved", "save_unconfirmed", "duplicate")
        )
        total = (
            len(states) - duplicates if self.extraction_status == "succeeded" else None
        )
        exposed = (
            bool({"summary", "terminal"}.intersection(self.prepared_copies))
            or self.terminal_delivery == "emitted"
            or self.summary_delivery
            in {
                "prepared",
                "finalized",
            }
        )
        if "pending" in states:
            saving = "not_attempted"
        elif uncertain:
            saving = "unconfirmed"
        elif saved:
            saving = "partially_saved" if unsaved else "all_saved"
        else:
            saving = "none_saved" if unsaved else "not_needed"
        return dict(
            validated_extracted_count=len(states),
            new_proposal_count=total,
            duplicate_count=duplicates,
            saved_count=saved,
            unsaved_count=unsaved,
            unconfirmed_count=uncertain,
            manual_action_count=unsaved + uncertain,
            new_review_items_emitted=(total or 0) if exposed else 0,
            save_status=saving,
        )

    def payload(self) -> dict[str, object]:
        payload = self.model_dump(mode="json")
        if not self.delivery_revision:
            payload.pop("delivery_revision")
        for proposal in payload["proposals"]:
            if proposal["duplicate_of"] is None:
                proposal.pop("duplicate_of")
        return {**payload, **self.counts()}


def _quoted_evidence(item: EvidenceReceipt, target: Path) -> str:
    quote = item.quote
    if "[" in quote or "<" in quote:
        source = item.source_locator
        destination = (
            target.as_posix()
            if Path(source).is_absolute()
            else f"{MEMORY_ROOT}/{target.name}"
        )
        env: dict[str, object] = {}
        if item.quote_reference_definitions or "]:" in quote:
            parse_markdown(f"{item.quote_reference_definitions}\n\n{quote}", env)
        definitions = reference_definitions(env)
        _, rendered = inline_evidence_links(
            source, quote, definitions, MAX_EXPANDED_SECTION_BYTES, destination
        )
        # The lesson can use a reference defined only in its source report.
        bindings = []
        for label, ref in definitions.items():
            href = evidence_destination(source, ref["href"], destination)
            bindings.append(f"[{label}]: {reference_target(href, ref['title'])}")
        quote = "\n\n".join(filter(None, (rendered, "\n".join(bindings))))
    return "\n".join("> " + line for line in quote.splitlines())


def _shorten_quote(quote: str, limit: int, assertion: str) -> str:
    if len(quote) <= limit:
        return quote
    required_links = ""
    # A shortened report can contain a link definition used by the lesson itself.
    if "[" in assertion and "]:" in quote:
        env: dict[str, object] = {}
        parse_markdown(quote, env)
        definitions = reference_definitions(env)
        bindings = dict.fromkeys(
            f"> [{label}]: {reference_target(href, title)}"
            for _, label, href, title in reference_bindings(
                assertion, inherited=definitions
            )
            if label in definitions
        )
        if bindings:
            required_links = "\n".join(bindings) + "\n>\n"
    preview = quote[: max(0, limit - len(required_links))]
    if preview and not preview.endswith("\n") and quote[len(preview)] != "\n":
        # A cut through a destination must not create a valid reference definition.
        preview += " …"
    return required_links + preview + _SHORTENED


def _lesson_evidence(
    evidence: tuple[EvidenceReceipt, ...],
    assertion: str,
    context_chars: int,
    target: Path,
) -> str:
    citations = [
        (
            f"{item.source_locator} ({item.evidence_id}, {item.source_sha256})\n",
            _quoted_evidence(item, target),
            "\n" + "\n".join("- " + entry for entry in item.provenance),
        )
        for item in evidence
    ]
    available = (
        _LESSON_CONTENT_CHARS
        - len(assertion)
        - context_chars
        - sum(
            len(source) + len(provenance) + len(_SHORTENED) + 2
            for source, _, provenance in citations
        )
    )
    limit = _LESSON_QUOTE_CHARS
    # When mandatory content already uses the budget, keep evidence for the report.
    if available >= len(citations):
        limit = min(limit, available)
    if sum(len(quote) for _, quote, _ in citations) > limit:
        limit //= len(citations)
    return "\n\n".join(
        source + _shorten_quote(quote, limit, assertion) + provenance
        for source, quote, provenance in citations
    )


def _comparison_title(title: str) -> str:
    """Compare presentation-only markup when the visible title is plain Markdown."""
    if not any(marker in title for marker in ("`", "*", "_")):
        return title
    parser = bounded_markdown_parser({})
    inline = parser.parseInline(title)[0]
    kinds = {token.type for token in inline.children or ()}
    if kinds == {"text"} or kinds - {
        "text",
        "code_inline",
        "em_open",
        "em_close",
        "strong_open",
        "strong_close",
    }:
        return title
    visible = visible_heading(inline)
    # Keep literal references and HTML inside their code spans.
    if "[" in visible or "<" in visible:
        return title
    plain = parser.parse(f"## {visible}")[1].children or ()
    if len(plain) == 1 and plain[0].type == "text" and plain[0].content == visible:
        return visible
    return title


def _topics_overlap(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return True
    return (
        _comparison_title(first.strip()).casefold()
        == _comparison_title(second.strip()).casefold()
    )


def _section_topic(section: MarkdownSection) -> str | None:
    parent = section.headings[-2] if len(section.headings) > 1 else None
    if parent and _comparison_title(parent).casefold() == MEMORY_TITLE.casefold():
        parent = None
    if LESSON_START in section.markdown:
        recorded = verified_lesson_topic(section.markdown)
        return recorded if _topics_overlap(recorded, parent) else None
    return parent


def classify_candidates(
    document: CandidateDocument,
    packet: EvidencePacket,
    sections: tuple[MarkdownSection, ...],
    target: Path,
    identity: LearningIdentity,
    root_aliases: Mapping[str, str] | None = None,
) -> tuple[Proposal, ...]:
    evidence_by_id = {item.evidence_id: item for item in packet.evidence}
    target_source = target.name
    proposals: list[Proposal] = []
    for index, candidate in enumerate(document.lessons):
        if (
            not candidate.evidence_ids
            or not set(candidate.evidence_ids) <= evidence_by_id.keys()
        ):
            raise ValueError("Unknown or missing evidence reference.")
        if (
            "\n" in candidate.title
            or not candidate.title.strip()
            or not candidate.body.strip()
        ):
            raise ValueError("Incomplete candidate title or body.")
        evidence = tuple(evidence_by_id[key] for key in candidate.evidence_ids)
        qualifications = tuple(
            dict.fromkeys(
                (
                    *candidate.qualifications,
                    *packet.qualifications,
                    *(q for item in evidence for q in item.qualifications),
                )
            )
        )
        assertion = f"## {candidate.title}\n\n{LESSON_START}\n\n{candidate.body}"
        if candidate.qualifications:
            assertion += "\n\n" + "\n".join("- " + q for q in candidate.qualifications)
        topic = candidate.tags[0] if candidate.tags else None
        topic_line = f"\n\nTopic: {topic}" if topic else ""
        limits = "\n".join(
            "- " + item
            for item in qualifications
            if item not in candidate.qualifications
        )
        excerpts = _lesson_evidence(
            evidence, assertion, len(limits) + len(topic_line), target
        )
        evidence_text = f"Evidence:\n{limits}\n\n{excerpts.strip()}{topic_line}"
        evidence_text = evidence_text.replace("\r\n", "\n").replace("\r", "\n")
        evidence_hash = hashlib.sha256(evidence_text.encode()).hexdigest()
        markdown = (
            f"{assertion}\n\n<!-- crewplane:evidence {evidence_hash} -->\n"
            f"{evidence_text}\n{EVIDENCE_END}\n\n{LESSON_END}"
        )
        heading = assertion.split("\n", 1)[0]
        substantive = lesson_assertion_meaning(target_source, markdown, root_aliases)
        duplicate = find_duplicate_section(
            sections, heading, substantive, topic, root_aliases
        )
        # Duplicates add no assertion beyond the canonical section or earlier proposal.
        prior_assertions = tuple(p for p in proposals if p.disposition != "duplicate")
        prior = next(
            (
                p
                for p in prior_assertions
                if _topics_overlap(topic, p.topic)
                and lesson_assertion_meaning(target_source, p.markdown, root_aliases)
                == substantive
            ),
            None,
        )
        title = _comparison_title(candidate.title).casefold()
        conflict = (
            candidate.conflicts_with_current_memory
            or any(
                s.headings
                and _comparison_title(s.headings[-1]).casefold() == title
                and _topics_overlap(topic, _section_topic(s))
                for s in sections
            )
            or any(
                _comparison_title(p.title).casefold() == title
                and _topics_overlap(topic, p.topic)
                for p in prior_assertions
            )
        )
        disposition: Literal["duplicate", "unsaved", "pending"] = (
            "duplicate" if duplicate or prior else "unsaved" if conflict else "pending"
        )
        proposals.append(
            Proposal(
                proposal_id=digest_payload(
                    (
                        identity.artifact_key,
                        identity.workflow_signature,
                        index,
                        markdown,
                    )
                ),
                title=candidate.title,
                markdown=markdown,
                qualifications=qualifications,
                evidence=evidence,
                intended_path=str(target),
                actual_paths=(str(target.parent / duplicate.path),)
                if duplicate
                else (),
                topic=topic,
                disposition=disposition,
                duplicate_of=prior.proposal_id if prior and not duplicate else None,
                reason="already_present"
                if duplicate
                else "duplicate_proposal"
                if prior
                else "conflicting_current_memory"
                if conflict
                else "",
            )
        )
    return tuple(proposals)


def lesson_assertion_meaning(
    source: str,
    markdown: str,
    link_aliases: Mapping[str, str] | None = None,
    inherited_references: str = "",
) -> str:
    assertion = (
        without_generated_evidence(markdown)
        .replace(LESSON_START + "\n\n", "", 1)
        .removesuffix(LESSON_END)
        .strip()
    )
    heading, separator, body = assertion.partition("\n")
    if heading.startswith("## "):
        assertion = f"## {_comparison_title(heading[3:])}{separator}{body}"
    if "[" not in assertion:
        return markdown_meaning(source, assertion, link_aliases)
    env: dict[str, object] = {}
    try:
        if inherited_references:
            parse_markdown(inherited_references, env)
        parse_markdown(markdown, env)
        definitions = reference_definitions(env)
        bindings = _assertion_bindings(source, assertion, definitions, link_aliases)
    except ValueError:
        return digest_payload((source, markdown, inherited_references))
    # A definition can separate paragraphs, code blocks, or container items.
    meaning = markdown_meaning(
        source,
        assertion,
        link_aliases,
        definitions or None,
        compare_blocks=bool(bindings),
    )
    return digest_payload((meaning, bindings)) if bindings else meaning


def _assertion_bindings(
    source: str,
    assertion: str,
    definitions: dict[str, ReferenceDefinition],
    link_aliases: Mapping[str, str] | None,
) -> tuple[str, ...]:
    env: dict[str, object] = {"references": definitions.copy()}
    blocks = parse_markdown(assertion, env)
    effective_definitions = reference_definitions(env)

    @cache
    def binding_digest(label: str) -> str:
        definition = effective_definitions[label]
        destination = markdown_link_destination(
            source, definition["href"], link_aliases
        )
        return digest_payload((label, destination, definition["title"]))

    return tuple(
        binding_digest(label) for token in blocks for label in reference_labels(token)
    )


def has_standalone_scope(section: MarkdownSection) -> bool:
    scope = section.scope
    if not scope or scope == f"# {MEMORY_TITLE}":
        return True
    return section.headings[:1] == (MEMORY_TITLE,) and not without_project_title(scope)


def _matching_lesson_markdown(section: MarkdownSection, heading: str) -> str | None:
    if section.markdown.partition("\n")[0].rstrip("\r") == heading:
        return section.markdown
    if (
        not section.headings
        or f"## {_comparison_title(section.headings[-1])}" != heading
    ):
        return None
    tokens = parse_markdown(section.markdown)
    first = tokens[0]
    if (
        first.type != "heading_open"
        or not first.map
        or first.map[0]
        or tokens[1].content != section.headings[-1]
    ):
        return None
    # Changing the level of a managed lesson edits its scope.
    if first.tag != "h2" and any(lesson_spans(tokens)):
        return None
    body = "".join(markdown_lines(section.markdown)[first.map[1] :])
    return heading + "\n" + body


def find_duplicate_section(
    sections: tuple[MarkdownSection, ...],
    heading: str,
    meaning: str,
    topic: str | None,
    link_aliases: Mapping[str, str] | None = None,
) -> MarkdownSection | None:
    if heading.startswith("## "):
        heading = f"## {_comparison_title(heading[3:])}"
    return next(
        (
            section
            for section in sections
            if (markdown := _matching_lesson_markdown(section, heading)) is not None
            and has_standalone_scope(section)
            and _topics_overlap(topic, _section_topic(section))
            and lesson_assertion_meaning(
                section.path, markdown, link_aliases, section.references
            )
            == meaning
        ),
        None,
    )
