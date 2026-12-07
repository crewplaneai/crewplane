"""Compare complete Markdown using source-relative evidence bindings."""

from collections.abc import Mapping

from .markdown import (
    BlockStructure,
    ReferenceDefinition,
    map_markdown_links,
)
from .markdown_delivery import normalize_html_evidence
from .markdown_evidence import HTML_EVIDENCE_ATTRIBUTES, has_html_evidence
from .markdown_uri import markdown_link_destination
from .models import digest_payload


def markdown_meaning(
    source: str,
    text: str,
    link_aliases: Mapping[str, str] | None = None,
    reference_context: dict[str, ReferenceDefinition] | None = None,
    compare_blocks: bool = False,
) -> str:
    targets: list[str] = []
    structure: list[BlockStructure] | None = [] if compare_blocks else None

    def resolve_link(prefix: str, target: str) -> str:
        destination = markdown_link_destination(source, target, link_aliases)
        if isinstance(destination, str):
            return prefix
        targets.append(digest_payload(destination))
        return "]("

    def resolve_html(target: str) -> str:
        return digest_payload(markdown_link_destination(source, target, link_aliases))

    try:
        normalized = (
            normalize_html_evidence(text, resolve_html)
            if has_html_evidence(text)
            else text
        )
        mapped = map_markdown_links(
            normalized,
            resolve_link,
            reject_unresolved_references=True,
            reference_context=reference_context,
            mapped_html=HTML_EVIDENCE_ATTRIBUTES,
            block_structure=structure,
        )
    except (IndexError, ValueError):
        return digest_payload((source, text))
    if reference_context is not None:
        mapped = mapped.strip("\r\n")
    return digest_payload((mapped, targets, structure))
