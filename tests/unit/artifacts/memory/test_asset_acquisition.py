from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import pytest

from crewplane.artifacts.memory import asset_acquisition
from crewplane.artifacts.memory.asset_acquisition import acquire_bundle
from tests.helpers.memory_asset_profile import write_release_bundle
from tests.helpers.platforms import symlink_or_skip


@pytest.mark.parametrize("python_minor", [13, 14, 15])
def test_offline_adoption_is_exact_and_owned(tmp_path: Path, monkeypatch, python_minor):
    from tests.helpers import memory_asset_profile

    monkeypatch.setattr(
        memory_asset_profile,
        "sys",
        SimpleNamespace(version_info=SimpleNamespace(major=3, minor=python_minor)),
    )
    source, destination = tmp_path / "source", tmp_path / "generation"
    profile = write_release_bundle(source)
    assert profile.runtimes[0].python_version == "3.13"
    destination.mkdir()
    acquire_bundle(profile, profile.runtimes[0], destination, source)
    for item in (*profile.sources, *profile.runtimes[0].packages):
        assert (destination / item.path).read_bytes() == (
            source / item.path
        ).read_bytes()
        assert (destination / item.path).stat().st_ino != (
            source / item.path
        ).stat().st_ino


@pytest.mark.parametrize(
    "damage",
    [
        "extra",
        "missing",
        "symlink",
        "digest",
        "hardlink",
        "missing-manifest",
        "wrong-manifest",
    ],
)
def test_offline_bundle_rejects_unsafe_inventory(tmp_path: Path, damage):
    source, destination = tmp_path / "source", tmp_path / "generation"
    profile = write_release_bundle(source)
    destination.mkdir()
    target = source / "encoder/model.onnx_data"
    if damage == "missing-manifest":
        (source / "manifest.json").unlink()
    elif damage == "wrong-manifest":
        (source / "manifest.json").write_bytes(b"{}")
    elif damage == "extra":
        (source / "encoder/unlisted.onnx").write_bytes(b"extra")
    elif damage == "missing":
        target.unlink()
    elif damage == "symlink":
        target.unlink()
        symlink_or_skip(target, source / "reranker/model.onnx_data")
    elif damage == "hardlink":
        target.unlink()
        target.hardlink_to(source / "reranker/model.onnx_data")
    else:
        target.write_bytes(b"evil")
    with pytest.raises(ValueError):
        acquire_bundle(profile, profile.runtimes[0], destination, source)


def test_offline_inventory_rejects_a_hardlinked_manifest_before_copying(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "generation"
    profile = write_release_bundle(source)
    (tmp_path / "other.json").hardlink_to(source / "manifest.json")

    with pytest.raises(ValueError, match=r"hardlink: .*manifest\.json"):
        acquire_bundle(profile, profile.runtimes[0], destination, source)

    assert not destination.exists()


@pytest.mark.parametrize("already_expired", [False, True])
def test_offline_inventory_stops_walking_at_deadline(
    tmp_path, monkeypatch, already_expired
):
    source, destination = tmp_path / "source", tmp_path / "generation"
    profile = write_release_bundle(source)
    deadline = 1.0
    now = deadline if already_expired else 0.0

    scandir = asset_acquisition.os.scandir

    def delayed_entries(directory):
        nonlocal now
        with scandir(directory) as entries:
            now = deadline
            yield next(entries)
            pytest.fail("continued the directory scan after expiry")

    def scan(directory):
        assert now < deadline, "started a directory scan after expiry"
        return closing(delayed_entries(directory))

    monkeypatch.setattr(asset_acquisition, "os", SimpleNamespace(scandir=scan))
    monkeypatch.setattr(
        asset_acquisition, "time", SimpleNamespace(monotonic=lambda: now)
    )
    with pytest.raises(TimeoutError, match="acquisition deadline"):
        acquire_bundle(profile, profile.runtimes[0], destination, source, deadline)
    assert not destination.exists()


@pytest.mark.parametrize(
    ("origin", "target", "accepted"),
    [
        (
            "huggingface.co",
            "https://us.aws.cdn.hf.co/xet-bridge-us/weights?signature=data",
            True,
        ),
        (
            "example.org",
            "https://us.aws.cdn.hf.co/xet-bridge-us/weights?signature=data",
            False,
        ),
        ("huggingface.co", "https://elsewhere.example/xet-bridge-us/weights", False),
        ("huggingface.co", "http://us.aws.cdn.hf.co/xet-bridge-us/weights", False),
        ("huggingface.co", "https://us.aws.cdn.hf.co/unrelated?signature=data", False),
    ],
)
def test_only_pinned_hub_sources_can_redirect_to_model_storage(
    origin, target, accepted, tmp_path, monkeypatch
):
    revision = "a" * 40
    source = asset_acquisition.PinnedSource(
        path="encoder/model.onnx",
        revision=revision,
        url=f"https://{origin}/model/resolve/{revision}/weights",
        sha256="f" * 64,
        size=1,
    )
    profile = write_release_bundle(tmp_path / "bundle")
    profile = profile.model_copy(update={"sources": (source,)})
    runtime = profile.runtimes[0].model_copy(update={"packages": ()})
    redirects = []

    class StopBeforeNetwork(Exception):
        pass

    def capture(*handlers):
        redirects.extend(h for h in handlers if hasattr(h, "redirect_request"))
        raise StopBeforeNetwork

    monkeypatch.setattr(asset_acquisition.urllib.request, "build_opener", capture)
    with pytest.raises(StopBeforeNetwork):
        acquire_bundle(profile, runtime, tmp_path / "stage")
    (redirect,) = redirects
    request = Request(source.url)
    if accepted:
        assert (
            redirect.redirect_request(request, None, 302, "", {}, target).full_url
            == target
        )
    else:
        with pytest.raises(ValueError, match="trusted revision"):
            redirect.redirect_request(request, None, 302, "", {}, target)


@pytest.mark.parametrize("payload", [b"", b"1", b"123", b"xx"])
def test_online_download_rejects_truncated_excess_and_wrong_hash(
    tmp_path, monkeypatch, payload
):
    import io
    from unittest.mock import Mock

    profile = write_release_bundle(tmp_path / "source")
    destination = tmp_path / "generation"
    destination.mkdir()
    response = io.BytesIO(payload)
    response.headers = {}

    opener = SimpleNamespace(open=Mock(return_value=response))
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    with pytest.raises(ValueError, match="size|digest"):
        acquire_bundle(profile, profile.runtimes[0], destination)
