"""Authenticated staging; online work runs inside the CLI-supervised worker."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from pydantic import Field

from crewplane.architecture.safe_file_operations import safe_file_operations
from crewplane.architecture.safe_file_reads import (
    bounded_file_chunks,
    read_contained_bytes,
    stable_file_signature,
)
from crewplane.artifacts.memory.asset_profile import (
    PinnedSource,
    ReleaseProfile,
    RuntimeLock,
)
from crewplane.artifacts.memory.scoring_assets import MANIFEST_LIMIT, AssetManifest
from crewplane.core.memory.models import FrozenModel


class AcquisitionRequest(FrozenModel):
    profile: ReleaseProfile
    deadline: float = Field(gt=0, allow_inf_nan=False)


class _PinnedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, source: PinnedSource) -> None:
        self.source = source

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        original, target = urlsplit(self.source.url), urlsplit(newurl)
        # The Hub serves large revision-pinned files through a signed Xet CDN URL.
        # Only the publisher can issue this redirect. The pinned size and SHA-256
        # still apply to the final response.
        publisher_cdn = (
            urlsplit(req.full_url).netloc == original.netloc == "huggingface.co"
            and target.netloc == "us.aws.cdn.hf.co"
            and target.path.startswith("/xet-bridge-us/")
        )
        same_revision = (
            target.netloc == original.netloc
            and not target.query
            and self.source.revision in target.path.split("/")
        )
        if (
            target.scheme != "https"
            or not (same_revision or publisher_cdn)
            or target.username
            or target.password
            or target.fragment
        ):
            raise ValueError("Asset redirect leaves its trusted revision-bound source.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def acquire_bundle(
    profile: ReleaseProfile,
    runtime: RuntimeLock,
    destination: Path,
    from_dir: Path | None = None,
    deadline: float | None = None,
    stop: Event | None = None,
) -> None:
    """Stage trusted bytes; the CLI owns online wall time, consent and cleanup."""
    deadline = time.monotonic() + 600.0 if deadline is None else deadline
    sources = (*profile.sources, *runtime.packages)
    if from_dir is not None:
        _validate_inventory(
            from_dir,
            {"manifest.json", *(item.path for item in sources)},
            deadline,
            stop,
        )
        manifest = AssetManifest.model_validate_json(
            read_contained_bytes(from_dir, "manifest.json", MANIFEST_LIMIT, deadline)
        )
        if manifest != profile.manifest:
            raise ValueError(
                "Offline manifest differs from the trusted release profile."
            )
    for source in sources:
        _check_active(deadline, stop)
        target = destination / source.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if from_dir is None:
            _download(source, target, deadline)
        else:
            _copy(source, from_dir, target, deadline, stop)
    _check_active(deadline, stop)
    (destination / "manifest.json").write_bytes(
        profile.manifest.model_dump_json().encode()
    )


def _validate_inventory(
    root: Path, expected: set[str], deadline: float, stop: Event | None
) -> None:
    _check_active(deadline, stop)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Offline bundle must be a regular directory, not a link.")
    found = set()
    directories = [root]
    while directories:
        _check_active(deadline, stop)
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                _check_active(deadline, stop)
                path = Path(entry.path)
                if entry.is_symlink():
                    raise ValueError(f"Offline bundle contains a symlink: {path}")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(path)
                elif not entry.is_file(follow_symlinks=False):
                    raise ValueError(f"Offline bundle contains a special file: {path}")
                elif entry.stat(follow_symlinks=False).st_nlink != 1:
                    raise ValueError(f"Offline bundle contains a hardlink: {path}")
                else:
                    found.add(path.relative_to(root).as_posix())
    if found != expected:
        raise ValueError(
            "Offline bundle inventory differs from the trusted release profile."
        )


def verify_file(
    root: Path, source: PinnedSource, deadline: float | None = None
) -> None:
    _copy(source, root, None, deadline)


def _copy(
    source: PinnedSource,
    root: Path,
    target: Path | None,
    deadline: float | None,
    stop: Event | None = None,
) -> None:
    _check_active(deadline, stop)
    with safe_file_operations().open_contained_file(root, source.path) as descriptor:
        initial = os.fstat(descriptor)
        if initial.st_size != source.size or initial.st_nlink != 1:
            raise ValueError(f"Pinned file size/link mismatch: {source.path}")
        digest = hashlib.sha256()
        output = target.open("xb") if target is not None else None
        try:
            for chunk in bounded_file_chunks(descriptor):
                _check_active(deadline, stop)
                digest.update(chunk)
                if output is not None:
                    output.write(chunk)
        finally:
            if output is not None:
                output.close()
        if stable_file_signature(initial) != stable_file_signature(
            os.fstat(descriptor)
        ) or stable_file_signature(initial) != stable_file_signature(
            (root / source.path).lstat()
        ):
            raise ValueError(f"Pinned file changed during read: {source.path}")
        if digest.hexdigest() != source.sha256:
            raise ValueError(f"Pinned file digest mismatch: {source.path}")


def _download(source: PinnedSource, target: Path, deadline: float | None) -> None:
    _check_active(deadline)
    opener = urllib.request.build_opener(_PinnedRedirects(source))
    timeout = (
        min(30.0, max(0.01, deadline - time.monotonic()))
        if deadline is not None
        else 30.0
    )
    request = urllib.request.Request(
        source.url, headers={"Accept-Encoding": "identity"}
    )
    with opener.open(request, timeout=timeout) as response, target.open("xb") as output:
        length = response.headers.get("Content-Length")
        if length is not None and int(length) != source.size:
            raise ValueError(f"Pinned download length mismatch: {source.path}")
        digest, received = hashlib.sha256(), 0
        while True:
            _check_active(deadline)
            chunk = response.read1(min(1024 * 1024, source.size - received + 1))
            _check_active(deadline)
            if not chunk:
                break
            received += len(chunk)
            if received > source.size:
                raise ValueError(
                    f"Pinned download exceeds declared size: {source.path}"
                )
            digest.update(chunk)
            output.write(chunk)
        if received != source.size or digest.hexdigest() != source.sha256:
            raise ValueError(f"Pinned download size/digest mismatch: {source.path}")


def _check_active(deadline: float | None, stop: Event | None = None) -> None:
    if stop is not None and stop.is_set():
        raise InterruptedError("Memory asset acquisition cancelled.")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Memory asset acquisition deadline expired.")


def main() -> None:
    """Internal blocking worker; only the CLI supervisor starts online acquisition."""
    try:
        request_path, destination = map(Path, sys.argv[1:3])
        request = AcquisitionRequest.model_validate_json(
            read_contained_bytes(request_path.parent, request_path.name, 8 * 1024**2)
        )
        acquire_bundle(
            request.profile,
            request.profile.runtime_for_current_platform(),
            destination,
            deadline=request.deadline,
        )
        print(json.dumps({"acquired": request.profile.digest}))
    except TimeoutError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(124) from error
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
