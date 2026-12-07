from __future__ import annotations

from datetime import datetime
from pathlib import Path

from crewplane.architecture.contracts.artifacts import RESULT_EXCERPT_CHARS, QuoteSpans
from crewplane.artifacts.atomic import atomic_write_text

from ..generated_files.catalog import (
    build_generated_file_links_section,
    build_generated_files_section,
)
from ..generated_files.detection import (
    GeneratedFileLink,
    GeneratedFileReferenceDetector,
)


def render_report_sections(
    sections: list[tuple[str, str]], header: str = "", footer: str = ""
) -> tuple[str, QuoteSpans]:
    """Record character spans for quoting reports without their document headings."""
    parts = [header]
    spans = []
    offset = len(header)
    for title, report in sections:
        heading = f"## {title}\n\n"
        start = offset + (len(heading) if title == "Output" else len("## "))
        end = offset + len(heading) + len(report)
        spans.append((start, end))
        parts.extend((heading, report, "\n\n---\n\n"))
        offset = end + len("\n\n---\n\n")
    if footer:
        title, separator, _ = footer.partition("\n\n")
        start = offset + len(title) + len(separator)
        spans.append((start, offset + len(footer)))
        parts.append(footer)
    return "".join(parts), tuple(
        (start, min(end, RESULT_EXCERPT_CHARS))
        for start, end in spans
        if start < RESULT_EXCERPT_CHARS and start < end
    )


def write_stage_result_file(
    result_file: Path,
    stage_name: str,
    result_sections: list[tuple[str, str]],
    generated_file_reference_content: list[str],
    generated_file_links: list[GeneratedFileLink],
    workspace_root: Path | None,
    generated_file_detector: GeneratedFileReferenceDetector | None,
) -> QuoteSpans:
    header = f"# {stage_name} Results\n\nGenerated: {datetime.now().isoformat()}\n\n"
    generated_files_section = generated_files_section_for_result(
        result_file,
        generated_file_reference_content,
        generated_file_links,
        workspace_root,
        generated_file_detector,
    )
    document, spans = render_report_sections(
        result_sections, header, generated_files_section or ""
    )
    atomic_write_text(result_file, document)
    return spans


def generated_files_section_for_result(
    result_file: Path,
    included_contents: list[str],
    generated_file_links: list[GeneratedFileLink],
    workspace_root: Path | None,
    generated_file_detector: GeneratedFileReferenceDetector | None,
) -> str | None:
    if generated_file_links:
        return build_generated_file_links_section(result_file, generated_file_links)
    if workspace_root is None or generated_file_detector is None:
        return None
    generated_files = generated_file_detector.detect("\n".join(included_contents))
    return build_generated_files_section(
        result_file,
        workspace_root,
        generated_files,
    )
