"""Real loopback TLS transfers exercise bounds without relaxing production trust."""

import asyncio
import io
import shutil
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console

from crewplane.artifacts.memory.asset_acquisition import acquire_bundle
from crewplane.artifacts.memory.asset_installation import (
    inspect_installation,
    installation_directory,
    installation_receipt_name,
    installation_transaction,
    publish_installation,
)
from crewplane.cli.memory import setup
from crewplane.cli.memory.acquisition import acquire_assets
from crewplane.version import SCHEMA_VERSION
from scripts.validation_policy import load_policy
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory

TIMEOUTS = load_policy().timeouts


@pytest.fixture
def https_source(tmp_path, monkeypatch):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required for the local TLS fixture")
    certificate, key = tmp_path / "certificate.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    bundle = tmp_path / "bundle"
    profile = write_release_bundle(bundle, matching_interpreter=True)
    release, first_byte, requested = (threading.Event() for _ in range(3))
    revision = "a" * 40

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            del format, args

        def do_GET(self):
            requested.set()
            _, _, mode, relative = self.path.split("/", 3)
            if relative != "encoder/model.onnx_data" and mode in {
                "drip",
                "headers",
                "chunk-extension",
                "chunk-trailer",
                "redirect-header",
            }:
                mode = "valid"
            try:
                self.respond(mode, relative)
            except (OSError, ssl.SSLError):
                pass
            finally:
                self.close_connection = True

        def drip(self, payload=b"x" * 512):
            for byte in payload:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                first_byte.set()
                if release.wait(0.03):
                    return
            release.wait(TIMEOUTS.scenario_seconds)

        def respond(self, mode, relative):
            if mode == "timeout":
                release.wait(TIMEOUTS.scenario_seconds)
                return
            if mode == "failure":
                self.send_error(503)
                return
            if mode in {"redirect", "cross-host"}:
                self.send_response(302)
                self.send_header(
                    "Location",
                    "/not-pinned/file"
                    if mode == "redirect"
                    else "https://evil.invalid/file",
                )
                self.end_headers()
                return
            payload = (bundle / relative).read_bytes()
            if mode in {"headers", "redirect-header"}:
                status = b"HTTP/1.1 200 OK\r\n"
                if mode == "redirect-header":
                    status = (
                        f"HTTP/1.1 302 Found\r\nLocation: /{revision}/valid/{relative}\r\n"
                    ).encode()
                self.wfile.write(status + b"X-Slow: ")
                self.drip()
                return
            self.send_response(200)
            if mode in {"truncated", "drip"}:
                self.send_header("Content-Length", str(len(payload)))
            if mode in {"chunked", "chunk-extension", "chunk-trailer"}:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if mode == "drip":
                self.drip(payload[:-1])
            elif mode in {"chunked", "chunk-extension", "chunk-trailer"}:
                self.wfile.write(f"{len(payload):x}".encode())
                if mode == "chunk-extension":
                    self.wfile.write(b";")
                    self.drip()
                    return
                self.wfile.write(b"\r\n" + payload + b"\r\n0\r\n")
                if mode == "chunk-trailer":
                    self.wfile.write(b"X-Slow: ")
                    self.drip()
                    return
                self.wfile.write(b"\r\n")
            else:
                self.wfile.write(
                    payload[:-1]
                    if mode == "truncated"
                    else payload + b"x"
                    if mode == "excess"
                    else payload
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    try:
        yield SimpleNamespace(
            base=f"https://localhost:{server.server_port}/{revision}",
            profile=profile,
            first_byte=first_byte,
            requested=requested,
            release=release,
            bundle=bundle,
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def remote_profile(fixture, mode):
    def remote(source):
        return source.model_copy(update={"url": f"{fixture.base}/{mode}/{source.path}"})

    return fixture.profile.model_copy(
        update={
            "sources": tuple(
                remote(source)
                for source in sorted(
                    fixture.profile.sources,
                    key=lambda source: source.path != "encoder/model.onnx_data",
                )
            ),
            "runtimes": tuple(
                runtime.model_copy(
                    update={"packages": tuple(map(remote, runtime.packages))}
                )
                for runtime in fixture.profile.runtimes
            ),
        }
    )


@pytest.mark.parametrize(
    "mode",
    [
        "valid",
        "chunked",
        "truncated",
        "excess",
        "failure",
        "redirect",
        "cross-host",
        "timeout",
    ],
)
def test_real_https_transfer_bounds(https_source, tmp_path: Path, mode):
    profile = remote_profile(https_source, mode)
    destination = tmp_path / "generation"
    destination.mkdir()
    runtime = profile.runtime_for_current_platform()
    deadline = time.monotonic() + TIMEOUTS.readiness_seconds
    if mode in {"valid", "chunked"}:
        asyncio.run(acquire_assets(profile, runtime, destination, None, deadline))
        for source in (*profile.sources, *runtime.packages):
            assert (destination / source.path).read_bytes() == (
                https_source.bundle / source.path
            ).read_bytes()
    else:
        with pytest.raises((ValueError, OSError)):
            asyncio.run(acquire_assets(profile, runtime, destination, None, deadline))
        assert https_source.requested.is_set()


def test_real_https_trickle_cannot_outlive_acquisition_deadline(https_source, tmp_path):
    profile = remote_profile(https_source, "drip")
    destination = tmp_path / "generation"
    destination.mkdir()
    deadline = time.monotonic() + TIMEOUTS.readiness_seconds
    with pytest.raises(TimeoutError):
        asyncio.run(
            acquire_assets(profile, profile.runtimes[0], destination, None, deadline)
        )
    assert https_source.first_byte.is_set()
    assert time.monotonic() < deadline + TIMEOUTS.cleanup_seconds
    assert not (destination / "manifest.json").exists()


def test_failed_online_repair_retains_previous_publication(https_source, tmp_path):
    profile = remote_profile(https_source, "chunk-extension")
    runtime, cache = profile.runtime_for_current_platform(), tmp_path / "cache"

    async def scenario():
        async with installation_transaction(profile, cache) as generation:
            acquire_bundle(profile, runtime, generation, https_source.bundle)
            install_fixture_runtime(generation, runtime)
            publish_installation(profile, cache, generation, runtime)
        original = inspect_installation(profile, cache)
        receipt = installation_directory(profile, cache) / installation_receipt_name(
            runtime
        )
        receipt_bytes = receipt.read_bytes()
        with pytest.raises(TimeoutError):
            async with installation_transaction(profile, cache) as attempt:
                await acquire_assets(
                    profile,
                    runtime,
                    attempt,
                    None,
                    time.monotonic() + TIMEOUTS.readiness_seconds,
                )
        assert https_source.first_byte.is_set()
        assert not attempt.exists()
        assert receipt.read_bytes() == receipt_bytes
        assert original.generation.exists()
        assert inspect_installation(profile, cache).generation == original.generation
        assert list(original.generation.parent.iterdir()) == [original.generation]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode", ["drip", "headers", "chunk-extension", "chunk-trailer", "redirect-header"]
)
def test_setup_wall_deadline_bounds_http_framing(
    https_source, tmp_path, monkeypatch, mode
):
    profile = remote_profile(https_source, mode)
    cache, project = tmp_path / "cache", tmp_path / "project"
    monkeypatch.setattr(setup, "resolve_cache_root", Mock(return_value=cache))
    config = project / ".crewplane/config.yml"
    config.parent.mkdir(parents=True)
    original = (f'version: "{SCHEMA_VERSION}"\nagents: {{}}\nsettings: {{}}\n').encode()
    config.write_bytes(original)
    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)
    monkeypatch.setattr(setup, "SETUP_TIMEOUT_SECONDS", TIMEOUTS.readiness_seconds)

    async def scenario():
        started = time.monotonic()
        task = asyncio.create_task(
            setup.initialize_memory(project, Console(file=io.StringIO()), True)
        )
        try:
            assert await asyncio.to_thread(
                https_source.first_byte.wait, TIMEOUTS.readiness_seconds
            )
            locations = list(cache.glob("*/generations/*"))
            assert len(locations) == 1
            done, _ = await asyncio.wait((task,), timeout=TIMEOUTS.scenario_seconds)
            assert task in done
            with pytest.raises(TimeoutError):
                await task
            assert (
                time.monotonic() - started
                < TIMEOUTS.readiness_seconds + TIMEOUTS.cleanup_seconds
            )
            assert not locations[0].exists()
            assert not list(installation_directory(profile, cache).glob("ready-*.json"))
            assert config.read_bytes() == original
            assert (project / ".crewplane/memory/MEMORY.md").is_file()
            async with installation_transaction(profile, cache, 0.1):
                pass
        finally:
            https_source.release.set()
            task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), TIMEOUTS.cleanup_seconds
            )

    asyncio.run(scenario())


@pytest.mark.race
@pytest.mark.parametrize(
    "mode", ["drip", "headers", "chunk-extension", "chunk-trailer", "redirect-header"]
)
def test_cancelled_trickle_drains_owned_worker_and_unpublished_generation(
    https_source, tmp_path, monkeypatch, mode
):
    profile = remote_profile(https_source, mode)
    cache = tmp_path / "cache"
    project = tmp_path / "project"
    monkeypatch.setattr(setup, "resolve_cache_root", Mock(return_value=cache))
    config = project / ".crewplane/config.yml"
    config.parent.mkdir(parents=True)
    original = (f'version: "{SCHEMA_VERSION}"\nagents: {{}}\nsettings: {{}}\n').encode()
    config.write_bytes(original)
    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)
    monkeypatch.setattr(setup, "SETUP_TIMEOUT_SECONDS", 10)

    async def scenario():
        task = asyncio.create_task(
            setup.initialize_memory(project, Console(file=io.StringIO()), True)
        )
        try:
            assert await asyncio.to_thread(
                https_source.first_byte.wait, TIMEOUTS.readiness_seconds
            )
            locations = list(cache.glob("*/generations/*"))
            assert len(locations) == 1
            cancelled_at = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert time.monotonic() - cancelled_at < 1
            assert locations and not locations[0].exists()
            assert not list(installation_directory(profile, cache).glob("ready-*.json"))
            assert config.read_bytes() == original
            assert (project / ".crewplane/memory/MEMORY.md").is_file()
            async with installation_transaction(profile, cache, 0.1):
                pass
        finally:
            https_source.release.set()
            task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), TIMEOUTS.cleanup_seconds
            )

    asyncio.run(scenario())


def test_online_init_publishes_after_worker_verification(
    https_source, tmp_path, monkeypatch
):
    profile = remote_profile(https_source, "valid")
    cache, project = tmp_path / "cache", tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)
    monkeypatch.setattr(setup, "resolve_cache_root", Mock(return_value=cache))
    verify = AsyncMock()
    monkeypatch.setattr(setup, "verify_runtime", verify)
    asyncio.run(setup.initialize_memory(project, Console(file=io.StringIO()), yes=True))
    assert https_source.requested.is_set()
    verify.assert_awaited_once()
    assert inspect_installation(profile, cache).state == "ready"
    assert (
        project / ".crewplane/memory/MEMORY.md"
    ).read_bytes() == b"# Project memory\n"
