"""Recognize and preserve the provenance written with generated lessons."""

import hashlib
import re
from collections.abc import Iterator

from markdown_it.token import Token

LESSON_START = "<!-- crewplane:lesson -->"
LESSON_END = "<!-- /crewplane:lesson -->"
EVIDENCE_END = "<!-- /crewplane:evidence -->"
_GENERATED_EVIDENCE = re.compile(
    r"\r?\n\r?\n<!-- crewplane:evidence ([0-9a-f]{64}) -->\r?\n(.*?)\r?\n"
    + re.escape(EVIDENCE_END),
    re.DOTALL,
)


def _evidence_digest(body: str) -> str:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode()).hexdigest()


def _intact_evidence(match: re.Match[str]) -> bool:
    return _evidence_digest(match[2]) == match[1]


def verified_evidence_spans(
    blocks: list[Token], lines: list[str], lessons: list[tuple[int, int]]
) -> Iterator[tuple[int, int]]:
    """Find intact evidence bounded by actual top-level lesson comments."""
    spans = iter(lessons)
    lesson = next(spans, None)
    start: int | None = None
    for token in blocks:
        if lesson is None:
            break
        if token.type != "html_block" or token.level or token.map is None:
            continue
        first, last = token.map
        while lesson is not None and first >= lesson[1]:
            start = None
            lesson = next(spans, None)
        if lesson is None or first < lesson[0]:
            continue
        marker = token.content.strip()
        if marker.startswith("<!-- crewplane:evidence "):
            start = first
        elif marker == EVIDENCE_END and start is not None:
            markdown = "".join(lines[start:last]).removesuffix("\n").removesuffix("\r")
            match = _GENERATED_EVIDENCE.fullmatch("\n\n" + markdown)
            if match and _intact_evidence(match):
                yield start, last
            start = None


def _replace_evidence_digest(match: re.Match[str], digest: str) -> str:
    offset = match.start(1) - match.start()
    return match[0][:offset] + digest + match[0][offset + len(match[1]) :]


def refresh_rebased_evidence(original: str, rewritten: str) -> str:
    """Refresh digests only for intact evidence whose links were rewritten."""
    if original == rewritten:
        return original
    previous = iter(_GENERATED_EVIDENCE.finditer(original))

    def refresh(match: re.Match[str]) -> str:
        before = next(previous)
        if match[2] != before[2] and _intact_evidence(before):
            return _replace_evidence_digest(match, _evidence_digest(match[2]))
        return match[0]

    return _GENERATED_EVIDENCE.sub(refresh, rewritten)


def verified_lesson_topic(markdown: str) -> str | None:
    evidence = _GENERATED_EVIDENCE.search(markdown)
    if evidence is None or markdown[evidence.end() :].strip() != LESSON_END:
        return None
    last_line = evidence[2].rpartition("\n")[2]
    if last_line.startswith("Topic: ") and _intact_evidence(evidence):
        return last_line.removeprefix("Topic: ").strip() or None
    return None


def without_generated_evidence(markdown: str) -> str:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    return _GENERATED_EVIDENCE.sub(
        lambda match: "" if _intact_evidence(match) else match[0],
        normalized,
    )


def generated_lesson_admission_text(markdown: str) -> str:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    if LESSON_START not in normalized:
        return normalized

    def excerpts(text: str) -> str:
        return "\n".join(
            line.removeprefix("> ")
            for line in text.splitlines()
            if line.startswith("> ")
        )

    cleaned = _GENERATED_EVIDENCE.sub(
        lambda match: (
            "\n\n" + (excerpts(match[2]) if _intact_evidence(match) else match[2])
        ),
        normalized,
    )
    return cleaned.replace(LESSON_START, "").replace(LESSON_END, "")


def verified_evidence_markdown(markdown: str) -> str:
    return _GENERATED_EVIDENCE.sub(
        lambda match: (
            _replace_evidence_digest(match, "verified")
            if _intact_evidence(match)
            else match[0]
        ),
        markdown,
    )
