"""Parse forward check requests from visible Markdown prose."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from itertools import chain

from .check_matching import CheckReference

FORWARD_REFERENCE = re.compile(
    r"\b(?:below|following|that\s+follows?)\b", re.IGNORECASE
)
_CHECK_MEMBER = r"([0-9]+)\b(?:\s*+\([^()]*+\))?"
_CHECK_ENUMERATION = (
    rf"\bchecks?\s+{_CHECK_MEMBER}"
    r"(?:(?:\s*[,;]\s*(?:(?:and(?:\s+then)?|then)\s+)?|\s+(?:and(?:\s+then)?|then)\s+)"
    rf"(?:check\s+)?{_CHECK_MEMBER})*+"
)
_NUMBERED_CHECKS = re.compile(_CHECK_ENUMERATION, re.IGNORECASE)
_RANGE_CONTINUATION = re.compile(
    r"\s*(?:through\s+|to\s+|[-–—]\s*)(?:checks?\s+)?[0-9]", re.IGNORECASE
)
_CHECK_NOUN = r"(?P<noun>checks?|verifications?)\b"
_CHECK_MENTION = re.compile(rf"\b{_CHECK_NOUN}", re.IGNORECASE)
_CHECK_COUNTS = {
    "both": 2,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_CHECK_COUNT = rf"(?:{'|'.join(_CHECK_COUNTS)}|[1-9][0-9]{{0,5}})"
_CHECK_MODIFIERS = r"(?:(?:required|platform|numbered)\s+){0,3}"
_LEADING_COUNT = rf"(?:(?P<before>{_CHECK_COUNT})\s+(?:of\s+)?(?:the\s+)?)?"
_FORWARD_SUFFIX = (
    r"\s+(?:(?:immediately|directly|listed|shown|described)\s+)*"
    r"(?:below\b(?!\s+[+-]?[0-9])|that\s+follows?\b)"
)
_FOLLOWING_CHECK = re.compile(
    rf"\b{_LEADING_COUNT}"
    rf"following\s+{_CHECK_MODIFIERS}"
    rf"(?:(?P<count>{_CHECK_COUNT})\s+{_CHECK_MODIFIERS})?{_CHECK_NOUN}",
    re.IGNORECASE,
)
_CHECK_SUFFIX = re.compile(
    rf"\b{_LEADING_COUNT}{_CHECK_MODIFIERS}"
    rf"{_CHECK_NOUN}{_FORWARD_SUFFIX}",
    re.IGNORECASE,
)
_NUMBERED_SUFFIX = re.compile(_FORWARD_SUFFIX, re.IGNORECASE)
_ATTACHED_CHECKS = re.compile(
    r"\s*(?:,\s*in (?:that )?order(?=\s*(?:[:.!?]|$))\s*:?|[:,])\s*"
    r"(?:(?P<start>start(?:ing)?\s+with\s+)|"
    r"first(?:\s*,)?\s+(?:(?:run|perform|complete|execute)\s+)?)?",
    re.IGNORECASE,
)
_PARENTHESIZED_CHECKS = re.compile(r"\s*\(\s*" + _CHECK_ENUMERATION, re.IGNORECASE)
_CHECK_ENUMERATION_END = re.compile(r"(?:\s*,\s*in that order\b)?\s*\)", re.IGNORECASE)
_SENTENCE_END = r"[.!?](?=\s|$)"
_ATTACHED_ENUMERATION_END = re.compile(rf"\s*(?:{_SENTENCE_END}|$)")
_ENUMERATION_ORDER = re.compile(
    r"\s*,\s*(?:in that order\b|start(?:ing)?\s+with\b)", re.IGNORECASE
)
_ATTACHED_QUALIFICATION = re.compile(
    r"\s*(?:;|(?:before|after|until|when|while|if|unless)\s+)",
    re.IGNORECASE,
)
_ENUMERATION_SENTENCE_END = re.compile(_SENTENCE_END)
_SENTENCE_TRANSITION = re.compile(
    rf"(?:(?!{_SENTENCE_END}).)*+{_SENTENCE_END}\s*", re.DOTALL
)
_PLATFORM_CHECK = re.compile(r"\bplatform\s", re.IGNORECASE)
_SEPARATE_REQUEST = re.compile(
    rf"\b(?:separately|independently|in addition|additional|another|a separate|"
    rf"{_CHECK_COUNT}\s+more\s+(?:checks?|verifications?))\b",
    re.IGNORECASE,
)
_QUANTIFIED_CHECK = re.compile(
    rf"\b(?:{_CHECK_COUNT}\s+{_CHECK_MODIFIERS}|"
    rf"(?:its|their|our|your)\s+own\s+{_CHECK_COUNT}\s+(?:[a-z][a-z-]*\s+){{0,3}})"
    rf"{_CHECK_NOUN}",
    re.IGNORECASE,
)
_OBLIGATION = re.compile(r"\s+(?:is|are)\s+(?:mandatory|required)$", re.IGNORECASE)
_BARE_RESTATEMENT = re.compile(
    r"\s*(?:are\s+(?:mandatory|required)\s*)?(?:[.!?]|$)", re.IGNORECASE
)
_CHECK_COMMAND = re.compile(r"\b(?:run|perform|complete|execute)(?:\s+the)?$")


def _attached_enumeration_complete(
    prose: str, end: int, next_request: int, numbers: dict[str, int], line: int
) -> bool:
    if _ATTACHED_ENUMERATION_END.match(prose, end, next_request):
        return True
    order = _ENUMERATION_ORDER.match(prose, end, next_request)
    qualification = order or _ATTACHED_QUALIFICATION.match(prose, end, next_request)
    if qualification is None:
        return False
    sentence_end = _ENUMERATION_SENTENCE_END.search(
        prose, qualification.end(), next_request
    )
    limit = sentence_end.start() if sentence_end is not None else next_request
    for group in _NUMBERED_CHECKS.finditer(prose, qualification.end(), limit):
        if order is None or _RANGE_CONTINUATION.match(prose, group.end(), limit):
            return False
        numbers.update(dict.fromkeys(re.findall(_CHECK_MEMBER, group[0]), line))
    return True


def following_check_reference(prose: str, line: int) -> CheckReference | None:
    if not FORWARD_REFERENCE.search(prose):
        return None
    reference = CheckReference()
    groups = {group.start(): group for group in _NUMBERED_CHECKS.finditer(prose)}
    for group in groups.values():
        if _NUMBERED_SUFFIX.match(prose, group.end()):
            reference.numbers.update(
                dict.fromkeys(re.findall(_CHECK_MEMBER, group[0]), line)
            )
    preceding_count: tuple[re.Match[str], int, bool] | None = None
    requests = sorted(
        chain(_FOLLOWING_CHECK.finditer(prose), _CHECK_SUFFIX.finditer(prose)),
        key=lambda match: (match.start("noun"), match.end()),
    )
    request_starts = [match.start("noun") for match in requests]
    request_starts.append(len(prose))
    for match in requests:
        after = match.end()
        attached = _ATTACHED_CHECKS.match(prose, after)
        names = groups.get(match.start("noun"))
        unfinished = False
        attached_end = None
        if names is None:
            if attached is not None:
                names = groups.get(attached.end())
                attached_end = names.end() if names is not None else attached.end()
            elif names := _PARENTHESIZED_CHECKS.match(prose, after):
                unfinished = _CHECK_ENUMERATION_END.match(prose, names.end()) is None
        numbers = (
            dict.fromkeys(re.findall(_CHECK_MEMBER, names[0]), line) if names else {}
        )
        if attached_end is not None:
            # A qualification stops at the next request in the same paragraph.
            next_request = request_starts[
                bisect_right(request_starts, attached_end, hi=len(requests))
            ]
            unfinished = not _attached_enumeration_complete(
                prose, attached_end, next_request, numbers, line
            )
        words = match.groupdict()
        count_word = (words.get("count") or words["before"] or "").casefold()
        count = (
            int(count_word)
            if count_word.isdecimal()
            else _CHECK_COUNTS.get(count_word, 0)
        )
        open_ended = (
            not count
            and match["noun"].casefold().endswith("s")
            and (
                not numbers
                or (
                    len(numbers) == 1
                    and attached is not None
                    and bool(attached["start"])
                )
            )
        )
        count = count or (0 if numbers or open_ended else 1)
        platform = bool(_PLATFORM_CHECK.search(match[0]))
        if count:
            if preceding_count is not None:
                earlier, earlier_count, earlier_platform = preceding_count
                if earlier.start("noun") != match.start("noun"):
                    intervening = prose[earlier.end() : match.start()]
                    unfinished |= not (
                        count_word == "both"
                        and count == earlier_count
                        and platform == earlier_platform
                        and _SENTENCE_TRANSITION.fullmatch(intervening)
                        and not _SEPARATE_REQUEST.search(intervening)
                        and not _QUANTIFIED_CHECK.search(intervening)
                        and _BARE_RESTATEMENT.match(prose, after)
                        and not numbers
                    )
                    if not unfinished and _CHECK_MENTION.search(intervening):
                        # The intervening check may have its own list elsewhere in scope.
                        reference.intact_scope_lines.add(line)
            preceding_count = (match, count, platform)
        reference.extend(
            CheckReference(
                numbers=numbers,
                counts={line: count} if count else {},
                open_ended=open_ended,
                platform=platform,
                open_after=line,
                ambiguous=unfinished,
            )
        )
    return reference or None


@dataclass(frozen=True)
class CountedScope:
    prefix: str
    suffix: str
    refers_back: bool

    def agrees_with(self, earlier: CountedScope) -> bool:
        if self.refers_back and not self.suffix:
            return True
        return self.suffix == earlier.suffix and (
            self.prefix == earlier.prefix or self.refers_back or earlier.refers_back
        )


def counted_request_scope(prose: str) -> CountedScope | None:
    """Identify the subject of a single counted introduction for restatement matching."""
    matches = iter(
        chain(_FOLLOWING_CHECK.finditer(prose), _CHECK_SUFFIX.finditer(prose))
    )
    match = next(matches, None)
    if match is None or _SEPARATE_REQUEST.search(prose):
        return None
    end = match.end()
    for other in matches:
        if other.start("noun") != match.start("noun"):
            return None
        end = max(end, other.end())
    if _QUANTIFIED_CHECK.search(prose, 0, match.start()) or _QUANTIFIED_CHECK.search(
        prose, end
    ):
        return None
    prefix = " ".join(prose[: match.start()].casefold().split())
    prefix = _CHECK_COMMAND.sub("", prefix).strip()
    suffix = " ".join(prose[end:].casefold().rstrip(".:!").split())
    suffix = _OBLIGATION.sub("", f" {suffix}").strip()
    both = (
        match.groupdict().get("count") or match["before"] or ""
    ).casefold() == "both"
    return CountedScope(prefix, suffix, both and not prefix)
