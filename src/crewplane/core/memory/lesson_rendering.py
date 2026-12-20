"""Render standalone advice; evidence and provider history belong in run receipts."""

from dataclasses import dataclass
from pathlib import Path

from .candidates import LessonProposal
from .markdown import (
    parse_markdown,
    reference_definitions,
    reference_labels,
    reference_target,
    trim_blank_lines,
)
from .markdown_delivery import evidence_destination
from .models import EvidenceReceipt
from .project import MEMORY_ROOT


@dataclass(frozen=True)
class RenderedCandidate:
    body: str
    references: str
    evidence: tuple[EvidenceReceipt, ...]
    topic: str | None

    @property
    def markdown(self) -> str:
        bound = "\n\n".join(filter(None, (self.body, self.references)))
        lines = bound.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return (
            "- "
            + lines[0]
            + "".join("\n  " + line if line else "\n" for line in lines[1:])
        )


def render_candidate(
    candidate: LessonProposal, evidence_by_id: dict[str, EvidenceReceipt], target: Path
) -> RenderedCandidate:
    evidence = tuple(evidence_by_id[key] for key in candidate.evidence_ids)
    body = trim_blank_lines(candidate.body)
    return RenderedCandidate(
        body,
        _advice_references(body, evidence, target),
        evidence,
        candidate.tags[0] if candidate.tags else None,
    )


def _advice_references(
    body: str, evidence: tuple[EvidenceReceipt, ...], target: Path
) -> str:
    """Carry only definitions used by advice, rejecting conflicting source bindings."""
    if "[" not in body:
        return ""
    definitions: dict[str, tuple[str, str]] = {}
    ambiguous: set[str] = set()
    for item in evidence:
        if item.kind != "agent_output":
            continue
        env: dict[str, object] = {}
        parse_markdown(f"{item.quote_reference_definitions}\n\n{item.excerpt}", env)
        relative_target = (
            target.as_posix().rpartition(MEMORY_ROOT + "/")[2] or target.name
        )
        destination = (
            target.as_posix()
            if Path(item.source_locator).is_absolute()
            else f"{MEMORY_ROOT}/{relative_target}"
        )
        for label, definition in reference_definitions(env).items():
            value = (
                evidence_destination(
                    item.source_locator, definition["href"], destination
                ),
                definition["title"],
            )
            if label in definitions and definitions[label] != value:
                ambiguous.add(label)
            definitions[label] = value
    # Retained provenance can supply a definition used by the advice. These
    # definitions are already in the proposal's document coordinate system;
    # unlike quoted source definitions, they must not be rebased a second time.
    for item in evidence:
        env = {}
        parse_markdown("\n\n".join(item.provenance), env)
        for label, definition in reference_definitions(env).items():
            value = (definition["href"], definition["title"])
            if label in definitions and definitions[label] != value:
                ambiguous.add(label)
            definitions[label] = value
    own: dict[str, object] = {}
    parse_markdown(body, own)
    inherited = {
        label: {"href": href, "title": title, "map": [0, 0]}
        for label, (href, title) in definitions.items()
    }
    env = {"references": inherited}
    blocks = parse_markdown(body, env)
    used = dict.fromkeys(label for token in blocks for label in reference_labels(token))
    if (set(used) & ambiguous) - reference_definitions(own).keys():
        raise ValueError("Advice has ambiguous evidence reference bindings.")
    bindings = [
        f"[{label}]: {reference_target(*definitions[label])}"
        for label in used
        if label in definitions and label not in reference_definitions(own)
    ]
    return "\n".join(bindings)
