from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console

from .rendering import print_literal

memory_app = typer.Typer(
    help="Initialize, search, and inspect editable project memory."
)


def run_command[T](operation: Coroutine[Any, Any, T]) -> T:
    try:
        return asyncio.run(operation)
    except (OSError, ValueError, TimeoutError) as exc:
        print_literal(Console(stderr=True), f"Memory error: {exc}")
        raise typer.Exit(1) from exc


@memory_app.command()
def search(
    query: str,
    max_records: Annotated[
        int | None,
        typer.Option(min=1, help="Override the project's complete-section limit."),
    ] = None,
    max_chars: Annotated[
        int | None, typer.Option(min=1, help="Override the project's character limit.")
    ] = None,
) -> None:
    """Inspect recall under the project policy and explicit omission reasons."""
    from crewplane.core.memory.selection import MemorySelection

    from .preflight import search_memory
    from .setup_project import require_memory_enabled

    async def execute() -> MemorySelection:
        root = Path.cwd()
        settings = require_memory_enabled(root)
        if max_records is not None:
            settings.max_records = max_records
        if max_chars is not None:
            settings.max_chars = max_chars
        return await search_memory(root, query, settings)

    selection = run_command(execute())
    print_literal(Console(), selection.rendered or "No memory context selected.")
    print_literal(
        Console(),
        f"Retrieval: {selection.retrieval_mode} ({selection.lexical_engine}). {selection.diagnostic}",
    )
    if selection.budget_exclusions:
        print_literal(
            Console(),
            f"{len(selection.budget_exclusions)} complete sections exceeded the delivery budget.",
        )


@memory_app.command("report")
def report(
    run: Annotated[
        str,
        typer.Option(
            "--run", help="Exact artifact key from the original run directory."
        ),
    ],
) -> None:
    """Reopen the complete historical learning report for one run."""
    from crewplane.artifacts.run_history import exact_run

    from .history import historical_report

    async def execute() -> None:
        project = Path.cwd()
        await historical_report(
            project, exact_run(project / ".crewplane", run), Console()
        )

    run_command(execute())


@memory_app.command("init")
def initialize(
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help="Prepare optional numerical evaluation assets without prompting.",
        ),
    ] = False,
    from_dir: Annotated[
        Path | None,
        typer.Option(
            "--from-dir", help="Use only an offline release bundle and wheelhouse."
        ),
    ] = None,
) -> None:
    """Create editable Markdown memory with keyword search."""
    from .setup import initialize_memory

    run_command(initialize_memory(Path.cwd(), Console(), yes, from_dir))


@memory_app.command("doctor")
def doctor_command() -> None:
    """Inspect project mode and trusted local readiness without changes or inference."""
    from .setup import doctor_memory

    run_command(doctor_memory(Path.cwd(), Console()))
