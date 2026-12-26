"""Real setup coordination with synthetic pinned bytes, not numerical acceptance."""

import asyncio
import socket
from io import StringIO
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console
from typer.testing import CliRunner

from crewplane.artifacts.memory import asset_installation
from crewplane.artifacts.memory.asset_installation import (
    inspect_installation,
    installation_directory,
)
from crewplane.cli.app import app
from crewplane.cli.memory import acquisition, managed_runtime, setup
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT
from tests.helpers.execution_environment import directory_environment
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

pytestmark = requires_project_memory


@pytest.fixture
def prepared_setup(tmp_path, monkeypatch):
    bundle, root, cache = (tmp_path / name for name in ("bundle", "project", "cache"))
    profile = write_release_bundle(bundle, matching_interpreter=True)
    root.mkdir()
    config = root / "workflow.task.md"
    config.write_bytes(b"authored workflow")
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_installation.workspace_cache_root",
        Mock(return_value=cache),
    )
    cache = cache / "memory"
    calls = []

    async def provision(generation, runtime, deadline):
        del deadline
        calls.append("provision")
        install_fixture_runtime(generation, runtime)
        return generation / "runtime/bin/python"

    async def verify(*args):
        del args
        calls.append("verify")

    def deny_network(*args, **kwargs):
        del args, kwargs
        pytest.fail("Setup attempted network access for an offline/local operation")

    async def deny_acquisition_child(*args, **kwargs):
        del args, kwargs
        pytest.fail(
            "Setup launched an online acquisition child for an offline/local operation"
        )

    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)
    monkeypatch.setattr(setup, "provision_runtime", provision)
    monkeypatch.setattr(setup, "verify_runtime", verify)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(acquisition, "run_command_once", deny_acquisition_child)
    monkeypatch.chdir(root)
    initialize_directory(root)
    return SimpleNamespace(
        root=root,
        cache=cache,
        bundle=bundle,
        profile=profile,
        config=config,
        calls=calls,
        runner=CliRunner(),
    )


def run_init(case, *args, input=None):
    return case.runner.invoke(
        app, ["memory", "init", "--from-dir", str(case.bundle), *args], input=input
    )


def test_cold_offline_init_then_repeat_preserves_lessons_and_authored_files(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    original = case.config.read_bytes()
    result = run_init(case, "--yes")
    assert result.exit_code == 0, result.output
    assert not (case.root / ".crewplane/config.yml").exists()
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).read_bytes() == b"# Project memory\n"
    assert case.calls == ["provision", "verify"]
    assert_offline_hybrid_recall(case, monkeypatch)
    before = filesystem_snapshot(case.root.parent)
    repeated = case.runner.invoke(app, ["memory", "init"])
    assert repeated.exit_code == 0, repeated.output
    assert (
        "Project memory ready at .crewplane/memory/MEMORY.md (1 Markdown file)."
        in repeated.output
    )
    assert "Numerical evaluation assets are ready." in repeated.output
    assert "Download models" not in repeated.output
    assert filesystem_snapshot(case.root.parent) == before
    assert case.config.read_bytes() == original
    assert case.calls == ["provision", "verify"]


@pytest.mark.parametrize("answer", ["n\n", ""])
def test_decline_and_eof_leave_project_cache_and_external_bytes_unchanged(
    prepared_setup, monkeypatch, answer
):
    case = prepared_setup
    monkeypatch.setattr(setup, "interactive", lambda console: bool(console))
    before = filesystem_snapshot(case.root.parent)
    result = run_init(case, input=answer)
    assert result.exit_code == 0, result.output
    assert f"  Install from offline bundle {case.bundle}" in result.output
    assert (
        "Install retrieval evaluation assets from this offline bundle? [y/N]"
        in result.output
    )
    assert "Download" not in result.output
    assert "declined. Using keyword search." in result.output
    assert filesystem_snapshot(case.root.parent) == before
    assert not case.calls


def test_missing_noninteractive_consent_never_mutates(prepared_setup, monkeypatch):
    case = prepared_setup
    monkeypatch.setattr(setup, "interactive", lambda console: not bool(console))
    before = filesystem_snapshot(case.root.parent)
    result = run_init(case)
    assert result.exit_code == 1
    assert "--yes" in result.output
    assert filesystem_snapshot(case.root.parent) == before
    assert not case.calls


def test_setup_deadline_restarts_after_consent(prepared_setup, monkeypatch):
    case = prepared_setup
    initial_time = monotonic()
    clock = SimpleNamespace(now=initial_time)
    inspect = Mock(wraps=setup.inspect_installation)
    acquire = AsyncMock(wraps=setup.acquire_assets)

    def confirm(prompt, default, prompt_suffix):
        assert prompt == "Install retrieval evaluation assets from this offline bundle?"
        assert default is False and prompt_suffix == " "
        clock.now += 90
        return True

    monkeypatch.setattr(setup, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(setup, "interactive", Mock(return_value=True))
    monkeypatch.setattr(setup.typer, "confirm", confirm)
    monkeypatch.setattr(setup, "inspect_installation", inspect)
    monkeypatch.setattr(setup, "acquire_assets", acquire)

    result = run_init(case)

    assert result.exit_code == 0, result.output
    assert inspect.call_args_list[0].kwargs["deadline"] == (
        initial_time + setup.SETUP_TIMEOUT_SECONDS
    )
    acquire.assert_awaited_once()
    assert acquire.await_args.args[-1] == clock.now + setup.SETUP_TIMEOUT_SECONDS
    assert inspect_installation(case.profile, case.cache).state == "ready"


@pytest.mark.race
def test_cancelled_setup_joins_verification_before_removing_generation(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    original_verify = setup.verify_managed_runtime
    release = Event()

    async def exercise():
        loop = asyncio.get_running_loop()
        started = loop.create_future()

        def verify_generation(generation, runtime, deadline):
            loop.call_soon_threadsafe(started.set_result, generation)
            assert release.wait(5), "Verification worker was not released."
            assert generation.is_dir()
            return original_verify(generation, runtime, deadline)

        monkeypatch.setattr(setup, "verify_managed_runtime", verify_generation)
        task = asyncio.create_task(
            setup.initialize_memory(
                case.root, Console(file=StringIO()), yes=True, from_dir=case.bundle
            )
        )
        try:
            generation = await asyncio.wait_for(asyncio.shield(started), 5)
            task.cancel()
            resumed = loop.create_future()
            loop.call_soon(resumed.set_result, None)
            await resumed  # Let the cancellation run before releasing the worker.
            assert not task.done()
            assert generation.is_dir()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert not generation.exists()
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())

    assert case.calls == ["provision"]
    assert inspect_installation(case.profile, case.cache).state == "missing"


@pytest.mark.race
def test_publication_has_no_cancellation_gap_during_final_recheck(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    verify_runtime = asset_installation.verify_managed_runtime

    async def exercise():
        loop = asyncio.get_running_loop()
        cancellations = []

        def request_cancellation():
            cancellations.append(task.cancel())

        def recheck_and_queue_cancel(*args, **kwargs):
            loop.call_soon_threadsafe(request_cancellation)
            return verify_runtime(*args, **kwargs)

        with monkeypatch.context() as publication:
            publication.setattr(
                asset_installation, "verify_managed_runtime", recheck_and_queue_cancel
            )
            task = asyncio.create_task(
                setup.initialize_memory(
                    case.root, Console(file=StringIO()), yes=True, from_dir=case.bundle
                )
            )
            (result,) = await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), 5
            )
        return result, cancellations

    result, cancellations = asyncio.run(exercise())

    assert case.calls == ["provision", "verify"]
    assert inspect_installation(case.profile, case.cache).state == "ready"
    assert result is None
    assert cancellations == [False]


@pytest.mark.race
def test_parent_acquisition_timeout_reports_incomplete_step_without_opt_in(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    original = case.config.read_bytes()
    locations, cancellations = [], []

    async def run(command, stdin, log, append, header, cwd, context, idle, environment):
        del command, stdin, log, append, header, context, idle, environment
        locations.append(cwd)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append(cwd)
            assert cwd.exists()
            raise

    monkeypatch.setattr(setup, "SETUP_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(acquisition, "run_command_once", run)
    result = case.runner.invoke(app, ["memory", "init", "--yes"])

    assert result.exit_code == 1, result.output
    assert "Memory error: Memory asset acquisition timed out." in result.output
    assert cancellations == locations and len(locations) == 1
    assert all(not path.exists() for path in locations)
    assert case.config.read_bytes() == original
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert inspect_installation(case.profile, case.cache).state == "missing"
    assert not list(
        (installation_directory(case.profile, case.cache) / "generations").iterdir()
    )
    assert not case.calls


@pytest.mark.race
def test_parent_runtime_timeout_reports_incomplete_step_without_opt_in(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    original = case.config.read_bytes()
    locations, cancellations = [], []

    async def run(command, stdin, log, append, header, cwd, context, idle, environment):
        del command, stdin, log, append, header, context, idle, environment
        locations.append(cwd)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append(cwd)
            assert cwd.exists()
            raise

    monkeypatch.setattr(setup, "SETUP_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(setup, "provision_runtime", managed_runtime.provision_runtime)
    monkeypatch.setattr(managed_runtime, "run_command_once", run)
    result = run_init(case, "--yes")

    assert result.exit_code == 1, result.output
    assert "Memory error: Memory managed runtime setup timed out." in result.output
    assert cancellations == locations and len(locations) == 1
    assert all(not path.exists() for path in locations)
    assert case.config.read_bytes() == original
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert inspect_installation(case.profile, case.cache).state == "missing"
    installation = installation_directory(case.profile, case.cache)
    assert not list(installation.glob("ready-*.json"))
    assert not list((installation / "generations").iterdir())
    assert not case.calls


@pytest.mark.parametrize("phase", ["rehash", "receipt"])
def test_setup_deadline_reclaims_unpublished_installation(
    prepared_setup, monkeypatch, phase
):
    from crewplane.artifacts.memory import asset_installation, io, runtime_integrity

    case = prepared_setup
    expired = SimpleNamespace(monotonic=lambda: float("inf"))
    if phase == "rehash":

        async def finish_inference(*args):
            del args
            monkeypatch.setattr(runtime_integrity, "time", expired)

        monkeypatch.setattr(setup, "verify_runtime", finish_inference)
    else:
        write_receipt = asset_installation.atomic_write_json

        def stage_receipt(*args, **kwargs):
            write_receipt(*args, **kwargs)
            monkeypatch.setattr(io, "time", expired)

        monkeypatch.setattr(asset_installation, "atomic_write_json", stage_receipt)

    original = case.config.read_bytes()
    result = run_init(case, "--yes")
    assert result.exit_code == 1, result.output
    assert "deadline expired" in result.output
    assert case.config.read_bytes() == original
    assert inspect_installation(case.profile, case.cache).state == "missing"
    assert not list(
        (installation_directory(case.profile, case.cache) / "generations").iterdir()
    )
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()


def test_marker_only_checkout_reuses_verified_cache_without_consent(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    assert run_init(case, "--yes").exit_code == 0
    second = case.root.parent / "second"
    second.mkdir()
    initialize_directory(second)
    monkeypatch.chdir(second)
    initialized = case.runner.invoke(app, ["memory", "init"])
    assert initialized.exit_code == 0, initialized.output
    assert (second / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert case.calls == ["provision", "verify"]


def test_consent_displays_only_current_wheels_and_enforced_space_before_download(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    lock = case.profile.runtime_for_current_platform()
    wheel = lock.packages[0]
    larger = wheel.model_copy(update={"size": wheel.size + 12345})
    other = lock.model_copy(
        update={"machine": "other", "packages": (larger, *lock.packages[1:])}
    )
    hosted_wheel = wheel.model_copy(
        update={"url": wheel.url.replace("example.invalid", "wheels.example.invalid")}
    )
    current = lock.model_copy(update={"packages": (hosted_wheel, *lock.packages[1:])})
    profile = case.profile.model_copy(update={"runtimes": (other, current)})
    monkeypatch.setattr(setup, "resolve_release_profile", Mock(return_value=profile))
    monkeypatch.setattr(setup, "interactive", Mock(return_value=True))
    acquire = AsyncMock(side_effect=AssertionError("unapproved download"))
    monkeypatch.setattr(setup, "acquire_assets", acquire)
    environment = directory_environment(case.root.parent / "environment")
    cache_root = Path(environment["HOME"]) / ".cache/crewplane"
    monkeypatch.setattr(
        asset_installation, "workspace_cache_root", Mock(return_value=cache_root)
    )
    (case.root / MEMORY_ROOT / "sessions.md").write_bytes(b"# Sessions\n")
    before = filesystem_snapshot(case.root.parent)
    result = case.runner.invoke(app, ["memory", "init"], env=environment, input="\n")
    assert result.exit_code == 0, result.output
    total = sum(item.size for item in (*profile.sources, *current.packages))
    assert (
        "Project memory ready at .crewplane/memory/MEMORY.md (2 Markdown files).\n"
        "Recall and learning can send tasks, lessons and agent answers to a provider.\n\n"
        "Optional numerical evaluation assets · test-only (onnx-cpu)\n"
        "  Memory search runs locally. Workflow recall uses the memory provider.\n"
        f"  Download {total / 1000:.1f} kB from example.invalid and wheels.example.invalid\n"
        "  Requires 3.0 MB free at ~/.cache/crewplane/memory\n\n"
        "Download models for retrieval evaluation? [y/N]"
    ) in result.output
    assert profile.licenses[0] not in result.output
    acquire.assert_not_awaited()
    assert filesystem_snapshot(case.root.parent) == before


@pytest.mark.parametrize("phase", ["provision_runtime", "verify_runtime"])
def test_failed_first_provision_leaves_checkout_uninitialized(
    prepared_setup, monkeypatch, phase
):
    case = prepared_setup
    monkeypatch.setattr(
        setup, phase, AsyncMock(side_effect=ValueError("model verification failed"))
    )
    result = run_init(case, "--yes")
    assert result.exit_code == 1 and "verification failed" in result.output
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert inspect_installation(case.profile, case.cache).state == "missing"


@pytest.mark.parametrize("damaged", ["model", "receipt"])
def test_failed_and_successful_offline_repair_preserve_marker_and_lessons(
    prepared_setup, monkeypatch, damaged
):
    case = prepared_setup
    assert run_init(case, "--yes").exit_code == 0
    assert_offline_hybrid_recall(case, monkeypatch)
    before = filesystem_snapshot(case.root)
    installed = inspect_installation(case.profile, case.cache)
    if damaged == "model":
        target = installed.generation / "encoder/model.onnx_data"
    else:
        target = next(
            installation_directory(case.profile, case.cache).glob("ready-*.json")
        )
    target.write_bytes(b"damaged")
    with monkeypatch.context() as broken:
        broken.setattr(
            setup,
            "verify_runtime",
            AsyncMock(side_effect=ValueError("inference failed")),
        )
        failed = run_init(case, "--yes")
    assert failed.exit_code == 1 and "inference failed" in failed.output
    assert filesystem_snapshot(case.root) == before
    assert list(installed.generation.parent.iterdir()) == [installed.generation]
    repaired = run_init(case, "--yes")
    assert repaired.exit_code == 0, repaired.output
    ready = inspect_installation(case.profile, case.cache)
    assert ready.state == "ready" and ready.generation != installed.generation
    assert list(installed.generation.parent.iterdir()) == [ready.generation]
    assert filesystem_snapshot(case.root) == before


@pytest.mark.race
@pytest.mark.parametrize("phase", ["lexical_dense_result", "lexical_rerank_result"])
def test_scoring_shares_the_installer_lock(prepared_setup, monkeypatch, phase):
    import fcntl

    from tests.helpers import hybrid_memory

    case = prepared_setup
    assert run_init(case, "--yes").exit_code == 0
    lock = installation_directory(case.profile, case.cache) / "installer.lock"
    score = getattr(hybrid_memory, phase)

    def score_during_repair_attempt(request):
        with lock.open("rb") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return score(request)

    monkeypatch.setattr(hybrid_memory, phase, score_during_repair_attempt)
    assert_offline_hybrid_recall(case, monkeypatch)


def test_init_retries_interrupted_cleanup_without_reinstalling(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    assert run_init(case, "--yes").exit_code == 0
    original = inspect_installation(case.profile, case.cache).generation
    (original / "encoder/model.onnx_data").unlink()
    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            asset_installation.shutil,
            "rmtree",
            Mock(side_effect=OSError("cleanup interrupted")),
        )
        result = run_init(case, "--yes")
    assert result.exit_code == 1 and "cleanup interrupted" in result.output
    ready = inspect_installation(case.profile, case.cache).generation
    assert ready != original and set(original.parent.iterdir()) == {original, ready}

    result = run_init(case, "--yes")
    assert result.exit_code == 0, result.output
    assert list(original.parent.iterdir()) == [ready]
    assert case.calls == ["provision", "verify", "provision", "verify"]


def test_init_restores_missing_installer_lock_without_reinstalling(prepared_setup):
    case = prepared_setup
    assert run_init(case, "--yes").exit_code == 0
    original = inspect_installation(case.profile, case.cache).generation
    lock = installation_directory(case.profile, case.cache) / "installer.lock"
    lock.unlink()
    assert inspect_installation(case.profile, case.cache).state == "missing"

    result = run_init(case, "--yes")
    assert result.exit_code == 0, result.output
    assert lock.is_file()
    assert inspect_installation(case.profile, case.cache).generation == original
    assert case.calls == ["provision", "verify"]


def test_marker_conflict_after_verification_preserves_authored_entry(
    prepared_setup, monkeypatch
):
    case = prepared_setup

    async def competing_writer(*args):
        del args
        (case.root / MEMORY_ROOT / MEMORY_FILE).write_bytes(b"authored content")

    monkeypatch.setattr(setup, "verify_runtime", competing_writer)
    failed = run_init(case, "--yes")
    assert failed.exit_code == 0, failed.output
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).read_bytes() == b"authored content"
    assert inspect_installation(case.profile, case.cache).state == "ready"


def assert_offline_hybrid_recall(case, monkeypatch):
    from crewplane.architecture.contracts import CommandResult
    from crewplane.cli.memory import scoring
    from crewplane.core.memory.scoring import DenseRequest, RerankRequest
    from tests.helpers.hybrid_memory import (
        ENVIRONMENT,
        enable_numerical_evaluation,
        lexical_dense_result,
        lexical_rerank_result,
    )

    (case.root / MEMORY_ROOT / MEMORY_FILE).write_bytes(
        b"- Protected reads: Preserve protected read boundaries.\n"
    )
    identity = case.profile.manifest.identity
    environment = ENVIRONMENT.model_copy(
        update={
            name: getattr(identity, f"{name}_version")
            for name in ("onnxruntime", "onnx", "numpy", "tokenizers")
        }
    )
    phases = []
    asset_roots = []

    async def run_worker(command, *args):
        import json

        del args

        payload = json.loads(Path(command[-2]).read_bytes())["request"]
        root = Path(command[-1])
        assert (root / "encoder/model.onnx").is_file()
        assert (root / "reranker/model.onnx").is_file()
        phases.append(payload["phase"])
        asset_roots.append(root)
        if payload["phase"] == "dense":
            result = lexical_dense_result(DenseRequest.model_validate(payload))
        else:
            result = lexical_rerank_result(RerankRequest.model_validate(payload))
        result = result.model_copy(update={"environment": environment})
        return CommandResult(0, result.model_dump_json(), "")

    monkeypatch.setattr(
        asset_installation, "resolve_release_profile", Mock(return_value=case.profile)
    )
    monkeypatch.setattr(scoring, "run_command_once", run_worker)
    with monkeypatch.context() as evaluation:
        enable_numerical_evaluation(evaluation)
        result = case.runner.invoke(app, ["memory", "search", "protected reads"])
    assert result.exit_code == 0, result.output
    assert "Preserve protected read boundaries." in result.output
    assert phases == ["dense", "rerank"]
    assert asset_roots[0] == asset_roots[1]
    assert not asset_roots[0].exists()
    assert (
        (case.root / MEMORY_ROOT / MEMORY_FILE)
        .read_text()
        .endswith("Preserve protected read boundaries.\n")
    )


def test_setup_rejects_installation_inside_offline_bundle_before_writing(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_installation.workspace_cache_root",
        Mock(return_value=case.bundle / "cache"),
    )
    bundle_before = filesystem_snapshot(case.bundle)
    config_before = case.config.read_bytes()

    result = run_init(case, "--yes")

    assert result.exit_code == 1
    assert "offline bundle and installation directory must be separate" in " ".join(
        result.output.split()
    )
    assert filesystem_snapshot(case.bundle) == bundle_before
    assert case.config.read_bytes() == config_before
    assert not case.calls


def test_bad_offline_bytes_leave_config_and_user_bundle_unchanged(prepared_setup):
    case = prepared_setup
    (case.bundle / "encoder/model.onnx_data").write_bytes(b"bad!")
    config_before = case.config.read_bytes()
    bundle_before = filesystem_snapshot(case.bundle)
    result = run_init(case, "--yes")
    assert result.exit_code == 1
    assert "digest mismatch" in result.output
    assert case.config.read_bytes() == config_before
    assert filesystem_snapshot(case.bundle) == bundle_before
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert not list(case.cache.glob("*/generations/*"))
    assert not case.calls


def test_missing_trust_profile_fails_before_consent_or_writes(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    from crewplane.artifacts.memory import asset_profile

    monkeypatch.setattr(asset_profile, "files", Mock(return_value=case.root))
    monkeypatch.setattr(
        setup, "resolve_release_profile", asset_profile.resolve_release_profile
    )
    monkeypatch.setattr(
        setup.typer, "confirm", Mock(side_effect=AssertionError("unexpected consent"))
    )
    before = filesystem_snapshot(case.root.parent)
    result = case.runner.invoke(app, ["memory", "init"])
    assert result.exit_code == 0, result.output
    assert (
        "Recall and learning can send tasks, lessons and agent answers" in result.output
    )
    assert "Optional numerical evaluation assets are unavailable" in result.output
    assert filesystem_snapshot(case.root.parent) == before


def test_publisher_requirements_prevent_init_before_cache_reuse(
    prepared_setup, monkeypatch
):
    case = prepared_setup
    profile = case.profile.model_copy(
        update={"required_actions": ("accept publisher terms",)}
    )
    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)
    before = filesystem_snapshot(case.root.parent)
    result = case.runner.invoke(app, ["memory", "init", "--yes"])
    assert result.exit_code == 1 and "accept publisher terms" in result.output
    assert filesystem_snapshot(case.root.parent) == before
    assert not case.calls


@pytest.mark.parametrize("interactive", [True, False])
def test_plain_init_keeps_lexical_ready_when_optional_profile_is_unavailable(
    prepared_setup, monkeypatch, interactive
):
    from unittest.mock import Mock

    case = prepared_setup
    monkeypatch.setattr(setup, "interactive", Mock(return_value=interactive))
    monkeypatch.setattr(
        setup,
        "resolve_release_profile",
        Mock(side_effect=ValueError("No numerical runtime for this platform.")),
    )
    result = case.runner.invoke(app, ["memory", "init"])
    assert result.exit_code == 0, result.output
    assert (
        "Recall and learning can send tasks, lessons and agent answers" in result.output
        and "No numerical runtime" in result.output
    )
    assert (case.root / MEMORY_ROOT / MEMORY_FILE).is_file()
    assert not case.calls
