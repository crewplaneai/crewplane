"""Initialize editable Markdown and optionally prepare numerical evaluation assets."""

from __future__ import annotations

import sys
import time
from dataclasses import replace
from functools import partial
from os.path import expanduser
from pathlib import Path
from urllib.parse import urlsplit

import typer
from rich import filesize
from rich.console import Console

from crewplane.artifacts.memory.asset_installation import (
    inspect_installation,
    installation_directory,
    installation_transaction,
    publish_installation,
    reclaim_unused_generations,
    resolve_cache_root,
)
from crewplane.artifacts.memory.asset_profile import (
    ReleaseProfile,
    RuntimeLock,
    resolve_release_profile,
)
from crewplane.artifacts.memory.index import prepare_memory
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.runtime_integrity import verify_managed_runtime
from crewplane.artifacts.memory.scoring_assets import PreparedAssets, prepare_assets
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.core.memory.project import project_memory_enabled
from crewplane.core.workspace.cache import paths_overlap

from .acquisition import acquire_assets
from .managed_runtime import provision_runtime, verify_runtime
from .preflight import prepare_project
from .rendering import print_literal
from .setup_project import (
    initialize_directory,
    read_memory_settings,
    require_memory_enabled,
)


def interactive(console: Console) -> bool:
    """Return whether stdin is a TTY and the output console is a terminal."""
    return sys.stdin.isatty() and console.is_terminal


SETUP_TIMEOUT_SECONDS = 3600.0


async def initialize_memory(
    root: Path, console: Console, yes: bool = False, from_dir: Path | None = None
) -> None:
    """Enable Markdown immediately. Preparing optional assets requires consent."""
    require_memory_enabled(root)
    _initialize_markdown(root, console)
    requested = yes or from_dir is not None
    can_prompt = interactive(console)
    deadline = time.monotonic() + SETUP_TIMEOUT_SECONDS
    try:
        profile = resolve_release_profile()
        runtime = profile.runtime_for_current_platform()
        if profile.required_actions:
            raise ValueError(
                "Publisher action required: " + "; ".join(profile.required_actions)
            )
        cache = resolve_cache_root(root)
        installed = inspect_installation(profile, cache, deadline=deadline)
    except (OSError, ValueError) as error:
        if requested:
            raise
        print_literal(
            console,
            f"Optional numerical evaluation assets are unavailable: {error}",
        )
        return
    if installed.state == "ready" and not requested:
        print_literal(console, "Numerical evaluation assets are ready.")
        return
    if installed.state != "ready":
        if not requested and not can_prompt:
            print_literal(
                console,
                "To prepare numerical evaluation assets, run crewplane memory init --yes.",
            )
            return
        _print_proposal(console, profile, runtime, cache, from_dir)
        if not yes and not _confirm_installation(console, from_dir, can_prompt):
            return
        deadline = time.monotonic() + SETUP_TIMEOUT_SECONDS
        await _ensure_installation(profile, cache, from_dir, deadline)
    await reclaim_unused_generations(profile, cache, deadline)
    print_literal(console, "Numerical evaluation assets are ready.")


def _initialize_markdown(root: Path, console: Console) -> None:
    path = initialize_directory(root)
    snapshot = capture_snapshot(root)
    prepare_memory(snapshot, False)
    file_count = len(snapshot.files)
    file_label = "Markdown file" if file_count == 1 else "Markdown files"
    print_literal(
        console,
        f"Project memory ready at {path.relative_to(root)} ({file_count} {file_label}).\n"
        "Recall and learning can send tasks, lessons and agent answers to a provider.",
    )


def _confirm_installation(
    console: Console, from_dir: Path | None, can_prompt: bool
) -> bool:
    if not can_prompt:
        raise ValueError("Memory init needs consent. Use --yes in noninteractive use.")
    console.print()
    try:
        consent = typer.confirm(
            "Download models for retrieval evaluation?"
            if from_dir is None
            else "Install retrieval evaluation assets from this offline bundle?",
            default=False,
            prompt_suffix=" ",
        )
    except (EOFError, typer.Abort):
        consent = False
    if not consent:
        print_literal(console, "Optional setup declined. Using keyword search.")
    return consent


def _print_proposal(
    console: Console,
    profile: ReleaseProfile,
    runtime: RuntimeLock,
    cache: Path,
    from_dir: Path | None,
) -> None:
    print_literal(
        console,
        f"\nOptional numerical evaluation assets · {profile.profile} ({profile.backend})\n"
        "  Memory search runs locally. Workflow recall uses the memory provider.",
    )
    if from_dir is None:
        sources = sorted(
            {
                urlsplit(source.url).netloc
                for source in (*profile.sources, *runtime.packages)
            }
        )
        download_size = filesize.decimal(profile.download_bytes(runtime))
        print_literal(
            console, f"  Download {download_size} from {' and '.join(sources)}"
        )
    else:
        print_literal(console, f"  Install from offline bundle {from_dir}")
    home = Path(expanduser("~"))
    cache_display = (
        Path("~") / cache.relative_to(home) if cache.is_relative_to(home) else cache
    )
    print_literal(
        console,
        f"  Requires {filesize.decimal(profile.disk_requirement)} free at {cache_display}",
    )


async def _ensure_installation(
    profile: ReleaseProfile,
    cache: Path,
    from_dir: Path | None,
    deadline: float,
) -> None:
    if from_dir is not None and paths_overlap(
        from_dir, installation_directory(profile, cache)
    ):
        raise ValueError(
            "The offline bundle and installation directory must be separate."
        )
    async with installation_transaction(
        profile, cache, timeout_seconds=SETUP_TIMEOUT_SECONDS, deadline=deadline
    ) as generation:
        installed = await complete_memory_io(
            partial(inspect_installation, profile, cache, deadline=deadline)
        )
        if installed.state == "ready":
            return
        runtime = profile.runtime_for_current_platform()
        await acquire_assets(profile, runtime, generation, from_dir, deadline)
        interpreter = await provision_runtime(generation, runtime, deadline)
        prepared = await complete_memory_io(
            partial(_prepare_runtime_assets, generation, runtime, interpreter, deadline)
        )
        await verify_runtime(prepared, profile, runtime, deadline)
        # Do not suspend between final revalidation and the guarded receipt commit.
        publish_installation(profile, cache, generation, runtime, deadline)


def _prepare_runtime_assets(
    generation: Path, runtime: RuntimeLock, interpreter: Path, deadline: float
) -> PreparedAssets:
    verify_managed_runtime(generation, runtime, deadline)
    return replace(
        prepare_assets(generation / "manifest.json", deadline),
        interpreter=interpreter,
    )


async def doctor_memory(root: Path, console: Console) -> None:
    """Inspect the Markdown corpus and managed installation without changing them."""
    if not read_memory_settings(root).enabled:
        print_literal(console, "Project memory: disabled by settings.memory.enabled")
        return
    enabled = project_memory_enabled(root)
    print_literal(console, f"Project memory: {'enabled' if enabled else 'disabled'}")
    print_literal(console, "Preparation and repair: crewplane memory init")
    print_literal(console, "Backend: lexical")
    if enabled:
        try:
            view = prepare_project(root, False)
        except (OSError, ValueError, TimeoutError) as error:
            print_literal(console, f"Canonical Markdown unavailable: {error}")
        else:
            print_literal(
                console, "Canonical Markdown: ready. Lexical retrieval available."
            )
            if view.diagnostic:
                print_literal(console, view.diagnostic)
    cache = resolve_cache_root(root)
    print_literal(console, f"Memory cache: {cache}")
    try:
        profile = resolve_release_profile()
    except ValueError as error:
        print_literal(console, str(error))
        return
    print_literal(console, f"Memory profile: {profile.profile} ({profile.backend})")
    installed = inspect_installation(profile, cache)
    print_literal(console, f"Installation: {installed.state}: {installed.detail}")
