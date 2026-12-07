"""Verify CSS URL arguments in authored inline styles."""

import re
from collections import deque
from collections.abc import Iterator
from typing import NamedTuple

_CSS_TOKEN = re.compile(
    r"""(?P<comment>/\*[\s\S]*?(?:\*/|$))|"[^"\n\r\f]*"|'[^'\n\r\f]*'|"""
    r"""(?<![\w#@\x80-\U0010ffff-])(?P<function>url|(?:-webkit-)?image-set)\(|(?P<invalid>['"\\])""",
    re.IGNORECASE,
)
_CSS_URL_TARGET = re.compile(
    r"""[ \t\n\r\f]*+(?P<argument>"([^"\n\r\f]*)"|'([^'\n\r\f]*)'|([^ \t\n\r\f'"()]*+))"""
    r"""[ \t\n\r\f]*+\)"""
)
_CSS_BOUNDARY = re.compile(
    r"/\*[^*]*+(?:\*(?!/)[^*]*+)*+\*/|"
    r'"(?:[^"\\\n\r\f]++|\\(?:\r\n|[\s\S]))*+"|'
    r"'(?:[^'\\\n\r\f]++|\\(?:\r\n|[\s\S]))*+'|\\(?:\r\n|[\s\S])|"
    r"""(?P<open>[({\[])|(?P<close>[)}\]])|(?P<separator>;)|(?P<invalid>/\*|['"])"""
)
_CSS_CLOSERS = {"(": ord(")"), "[": ord("]"), "{": ord("}")}


class CSSURL(NamedTuple):
    start: int
    end: int
    value: str


def css_url_spans(style: str) -> Iterator[CSSURL]:
    """Yield verified URL arguments without interpreting CSS strings or comments."""
    position = 0
    while token := _CSS_TOKEN.search(style, position):
        position = token.end()
        if token["comment"]:
            continue
        function = token["function"]
        if (
            token["invalid"]
            or "\\" in token[0]
            or (function is not None and function.lower() != "url")
        ):
            raise ValueError("An inline CSS destination cannot be verified.")
        if function is None:
            continue
        match = _CSS_URL_TARGET.match(style, position)
        if match is None:
            raise ValueError("An inline CSS destination cannot be verified.")
        start, end = match.span("argument")
        target = next(group for group in match.groups()[1:] if group is not None)
        if "\\" in target:
            raise ValueError("An inline CSS destination cannot be verified.")
        if target:
            yield CSSURL(start, end, target)
        position = match.end()


def _declarations(style: str) -> Iterator[tuple[int, str]]:
    start = 0
    closers = bytearray()
    for token in _CSS_BOUNDARY.finditer(style):
        if token["invalid"]:
            return
        if opener := token["open"]:
            closers.append(_CSS_CLOSERS[opener])
        elif closer := token["close"]:
            if not closers or closers.pop() != ord(closer):
                return
        elif token["separator"] and not closers:
            yield start, style[start : token.start()]
            start = token.end()
    if not closers:
        yield start, style[start:]


def deliverable_css_urls(style: str) -> Iterator[CSSURL]:
    """Keep verified declarations when another declaration has opaque CSS."""
    for offset, declaration in _declarations(style):
        try:
            deque(css_url_spans(declaration), maxlen=0)
        except ValueError:
            continue
        for start, end, target in css_url_spans(declaration):
            yield CSSURL(offset + start, offset + end, target)
