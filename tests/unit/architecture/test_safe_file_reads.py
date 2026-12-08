import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from crewplane.architecture import safe_file_reads
from crewplane.architecture.safe_file_reads import (
    copy_regular_file,
    read_contained_bytes,
)


@pytest.mark.parametrize(
    "payload",
    [b"LF\n", b"CRLF\r\nCtrl-Z\x1a\xff", "Unicode 日本語 🌍".encode() * 130000],
    ids=["lf", "crlf-control-invalid", "unicode-large"],
)
def test_bounded_read_and_copy_preserve_bytes(tmp_path, payload) -> None:
    source = tmp_path / "source"
    source.write_bytes(payload)
    copy_regular_file(source, tmp_path / "copy")
    assert read_contained_bytes(tmp_path, "source", len(payload)) == payload
    assert (tmp_path / "copy").read_bytes() == payload
    with pytest.raises(ValueError, match="limit"):
        read_contained_bytes(tmp_path, "source", len(payload) - 1)


def test_copy_refuses_hardlinked_destination_without_truncating(tmp_path) -> None:
    source, target, alias = (tmp_path / name for name in ("source", "target", "alias"))
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    os.link(target, alias)
    with pytest.raises(ValueError):
        copy_regular_file(source, target)
    assert target.read_bytes() == alias.read_bytes() == b"old"


def test_copy_handles_short_writes(tmp_path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"complete byte stream")
    original = os.write

    def short_write(descriptor, payload):
        return original(descriptor, payload[:3])

    with patch("crewplane.architecture.safe_file_reads.os.write", new=short_write):
        copy_regular_file(source, tmp_path / "copy")
    assert (tmp_path / "copy").read_bytes() == source.read_bytes()


def test_copy_leaves_partial_destination_and_closes_it_on_zero_progress(
    tmp_path, monkeypatch
) -> None:
    source, target = tmp_path / "source", tmp_path / "copy"
    source.write_bytes(b"complete byte stream")
    target.write_bytes(b"previous contents")
    original = os.write
    descriptors: list[int] = []

    def stop_after_short_write(descriptor: int, payload: memoryview) -> int:
        descriptors.append(descriptor)
        return original(descriptor, payload[:3]) if len(descriptors) == 1 else 0

    monkeypatch.setattr(safe_file_reads.os, "write", stop_after_short_write)
    with pytest.raises(OSError, match="Copy made no write progress"):
        copy_regular_file(source, target)

    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert target.read_bytes() == b"com"
    assert source.read_bytes() == b"complete byte stream"


@pytest.mark.parametrize(
    ("payload_size", "expire_on_read"),
    [(2 * 1024 * 1024, 1), (1, 2)],
    ids=["after-data", "after-eof"],
)
def test_contained_read_stops_at_deadline_without_consuming_later_chunks(
    tmp_path, monkeypatch, payload_size: int, expire_on_read: int
) -> None:
    payload = b"x" * payload_size
    source = tmp_path / "source"
    source.write_bytes(payload)
    now, reads = [0.0], []
    original = os.read

    def read(descriptor, size):
        reads.append(size)
        result = original(descriptor, size)
        if len(reads) == expire_on_read:
            now[0] = 2.0
        return result

    monkeypatch.setattr(
        safe_file_reads, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    monkeypatch.setattr(safe_file_reads.os, "read", read)
    with pytest.raises(TimeoutError, match="deadline"):
        read_contained_bytes(tmp_path, "source", len(payload), 1.0)
    assert len(reads) == expire_on_read
    assert source.read_bytes() == payload


@pytest.mark.parametrize(
    ("read_result", "message"),
    [
        (b"", "File changed during protected read"),
        (b"longer", "File grew beyond its read limit"),
    ],
    ids=["early-eof", "extra-byte"],
)
def test_contained_read_reports_size_failure_before_final_metadata_lookup(
    tmp_path, monkeypatch, read_result: bytes, message: str
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"short")
    original = os.fstat

    def read(descriptor: int, size: int) -> bytes:
        def unavailable_stat(candidate: int) -> os.stat_result:
            if candidate == descriptor:
                raise PermissionError(f"Cannot check descriptor {candidate}")
            return original(candidate)

        patched.setattr(safe_file_reads.os, "fstat", unavailable_stat)
        return read_result[:size]

    with monkeypatch.context() as patched:
        patched.setattr(safe_file_reads.os, "read", read)
        with pytest.raises(ValueError, match=message):
            read_contained_bytes(tmp_path, "source", 5)


@pytest.mark.parametrize("operation", ["copy", "read"])
def test_changed_descriptor_takes_precedence_over_named_path_stat_error(
    tmp_path, monkeypatch, operation: str
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"contents")
    original = safe_file_reads.stable_file_signature
    captured_initial = False

    def signature(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
        nonlocal captured_initial
        device, inode, size, modified, timestamp, links = original(metadata)
        if captured_initial:
            modified += 1
        else:
            captured_initial = True
            patched.setattr(type(source), "lstat", unavailable_path_stat)
        return device, inode, size, modified, timestamp, links

    def unavailable_path_stat(path: Path) -> os.stat_result:
        raise PermissionError(f"Cannot check {path}")

    with monkeypatch.context() as patched:
        patched.setattr(safe_file_reads, "stable_file_signature", signature)
        if operation == "copy":
            with pytest.raises(ValueError, match="Source changed during copy"):
                copy_regular_file(source, tmp_path / "copy")
        else:
            with pytest.raises(ValueError, match="File changed during protected read"):
                read_contained_bytes(tmp_path, "source")
