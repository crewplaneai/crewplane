"""Resolve and compare source-relative URI paths in Markdown evidence."""

import re
from collections.abc import Mapping
from itertools import chain
from string import ascii_letters, digits
from urllib.parse import quote, unquote, urlsplit

_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
_UNRESERVED = frozenset(ascii_letters + digits + "-._~")
_DOT_SEGMENT = re.compile(r"(?:^|(?<=/))((?:\.|%2[eE]){1,2})(?:/|$)")
_URL_EDGE_WHITESPACE = "".join(map(chr, range(33)))
_URL_IGNORED_WHITESPACE = str.maketrans("", "", "\t\n\r")


def normalize_html_url(target: str) -> str:
    return target.strip(_URL_EDGE_WHITESPACE).translate(_URL_IGNORED_WHITESPACE)


def target_depends_on_source(target: str, directory_changed: bool) -> bool:
    target = target.strip(" \t\n\f\r")
    if target.startswith("/") or (url := urlsplit(target)).scheme:
        return False
    return directory_changed or not url.path


def decode_unreserved(path: str) -> str:
    """Decode percent escapes that cannot introduce URI delimiters."""

    def replace(match: re.Match[str]) -> str:
        decoded = chr(int(match[0][1:], 16))
        return decoded if decoded in _UNRESERVED else match[0]

    return _PERCENT_ESCAPE.sub(replace, path)


def resolve_markdown_uri_path(source: str, path: str) -> str:
    # Validate the escapes without changing the URI octets or empty segments.
    unquote(path, errors="strict")
    return resolve_uri_path(source, path)


def relative_uri_path(path: str, destination: str) -> str:
    if destination:
        directory = quote(destination, safe="/").split("/")[:-1]
        segments = path.split("/")
        common = 0
        for base, segment in zip(directory, segments[:-1], strict=False):
            if base != segment:
                break
            common += 1
        path = "/".join([".."] * (len(directory) - common) + segments[common:])
    slash, colon = path.find("/"), path.find(":")
    if not path or slash == 0 or (colon >= 0 and (slash < 0 or colon < slash)):
        return "./" + path
    return path


def resolve_uri_path(source: str, path: str) -> str:
    source_uri = quote(source, safe="/")
    if not path:
        return source_uri
    directory, slash, _ = source_uri.rpartition("/")
    prefix = directory + slash
    dots = _DOT_SEGMENT.finditer(path)
    first = next(dots, None)
    if first is None:
        return prefix + path

    # Keep the resolved segments in a byte buffer, with one trailing slash per
    # segment. Empty segments require one byte regardless of separator density.
    resolved = bytearray(prefix, "utf-8")
    cursor = 0
    for match in chain((first,), dots):
        resolved.extend(path[cursor : match.start()].encode())
        cursor = match.end()
        if len(match[1]) in (1, 3):
            continue
        previous = resolved.rfind(b"/", 0, len(resolved) - 1) + 1
        if not resolved or (
            len(resolved) - previous == 3 and resolved.endswith(b"../")
        ):
            resolved.extend(b"../")
        else:
            del resolved[previous:]
    resolved.extend(path[cursor:].encode())
    return resolved.decode()


def markdown_link_destination(
    source: str, target: str, link_aliases: Mapping[str, str] | None
) -> str | tuple[str, str, str, str, str]:
    if urlsplit(target).scheme or target.startswith("/"):
        return target
    path_and_query, fragment_marker, fragment = target.partition("#")
    path, query_marker, query = path_and_query.partition("?")
    resolved = resolve_markdown_uri_path(source, path)
    if link_aliases:
        resolved = link_aliases.get(resolved, resolved)
    unquote(fragment, errors="strict")
    return resolved, query_marker, query, fragment_marker, fragment
