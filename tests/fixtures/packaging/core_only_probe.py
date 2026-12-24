"""Exercise non-numerical CLI/preflight paths with optional imports forbidden."""

import asyncio
import hashlib
import importlib.abc
import importlib.metadata
import json
import os
import pkgutil
import socket
import sys
from pathlib import Path

NUMERICAL = {
    "torch",
    "transformers",
    "safetensors",
    "sentencepiece",
    "numpy",
    "onnx",
    "onnxruntime",
    "tokenizers",
}
REMOVED = {"torch", "transformers", "safetensors", "sentencepiece"}


class NoNumericalImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        del path, target
        if fullname.partition(".")[0] in NUMERICAL:
            raise AssertionError(f"Core path attempted numerical import: {fullname}")
        return None


def exercise_preflight(root: Path) -> str:
    from rich.console import Console

    from crewplane.cli.memory.setup import initialize_memory
    from crewplane.cli.run.preflight import compile_workflow_preview
    from crewplane.core.config import Config
    from crewplane.core.memory.project import MEMORY_ROOT, project_memory_enabled
    from crewplane.core.preflight.source import PreflightWorkflowSource
    from crewplane.core.workflow.models import WorkflowPlan
    from crewplane.version import SCHEMA_VERSION

    config = Config.model_validate(
        {
            "version": SCHEMA_VERSION,
            "agents": {"alpha": {"cli_cmd": ["mock"]}},
            "settings": {
                "integrations": {
                    "invoker": {
                        "implementation": "mock",
                        "options": {"observation_delay_seconds": 0},
                    }
                },
            },
        }
    )
    if os.name == "nt":
        return "not applicable: project memory requires POSIX flock"
    root.mkdir()
    from io import StringIO

    asyncio.run(initialize_memory(root, Console(file=StringIO())))
    for scenario in (
        "empty",
        "ineligible",
        "eligible_missing_assets",
    ):
        if scenario == "ineligible":
            (root / MEMORY_ROOT / "local.md").write_bytes(
                b"- For protected reads, use an explicit limit.\n  Keep bounds.\n"
            )
        before = {
            str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()
        }
        workflow = WorkflowPlan.model_validate(
            {
                "name": "Core only",
                "memory": True,
                "nodes": [
                    {
                        "id": "work",
                        "mode": "sequential",
                        "providers": [{"provider": "alpha"}],
                        "prompt_segments": [
                            {
                                "role": "shared",
                                "content": "the and"
                                if scenario == "ineligible"
                                else "protected reads",
                            }
                        ],
                    }
                ],
            }
        )
        preview = compile_workflow_preview(
            config,
            PreflightWorkflowSource.from_workflow(
                workflow, project_memory_enabled=project_memory_enabled(root)
            ),
            Console(),
            True,
            "read_only",
            root,
        )
        assert before == {
            str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()
        }
        assert not preview.has_errors(), preview.diagnostics
        assert len(preview.memory_selections) == 1
        selection = preview.memory_selections[0]
        assert selection.numerical_identity is None
        assert selection.rendered == ""
        if scenario == "eligible_missing_assets":
            assert (
                preview.pending_memory_roles == 1 and preview.workflow_signature is None
            )
            from crewplane.cli.run.execution import execute_workflow_run

            child_source = PreflightWorkflowSource.from_workflow(
                workflow,
                root_workflow_path=root / "check.task.md",
                project_memory_enabled=True,
            )
            completed = asyncio.run(
                execute_workflow_run(
                    config,
                    child_source,
                    False,
                    True,
                    Console(quiet=True),
                    project_root=root,
                )
            )
            assert completed.plan.memory_recall_completed
            assert completed.plan.memory_selections[0].retrieval_mode == "model"
            assert completed.plan.memory_selections[0].selected == ()
    from typer.testing import CliRunner

    from crewplane.cli.app import app

    before = {
        str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }
    previous = Path.cwd()
    try:
        os.chdir(root)
        result = CliRunner().invoke(app, ["memory", "doctor"])
        assert result.exit_code == 0, result.output
        assert "crewplane memory init" in result.output
        assert "Project memory: enabled" in result.output
    finally:
        os.chdir(previous)
    assert before == {
        str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }
    try:
        os.chdir(root)
        search = CliRunner().invoke(app, ["memory", "search", "protected reads"])
        assert search.exit_code == 0, search.output
        assert "Keep bounds." in search.output and "Retrieval: lexical" in search.output
    finally:
        os.chdir(previous)
    return "Offline initialization, lexical search, frozen recall and read-only doctor validated"


def main() -> None:
    def deny_network(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"} and (
            event == "socket.getaddrinfo"
            or args[0].family in {socket.AF_INET, socket.AF_INET6}
        ):
            raise AssertionError(f"Core path attempted network access: {event}")

    sys.addaudithook(deny_network)
    distributions = {
        distribution.metadata["Name"].lower().replace("_", "-"): distribution.version
        for distribution in importlib.metadata.distributions()
    }
    mode = sys.argv[2]
    assert mode in {"core", "memory", "imports", "without_sqlite"}, mode
    if mode == "without_sqlite":
        sys.modules["_sqlite3"] = None
    if mode in {"core", "memory"}:
        assert not REMOVED.intersection(distributions), distributions
        expected = NUMERICAL - REMOVED if mode == "memory" else set()
        assert NUMERICAL.intersection(distributions) == expected, distributions
    original_version = importlib.metadata.version

    def core_version(name: str) -> str:
        assert name.lower().replace("_", "-") not in NUMERICAL, name
        return original_version(name)

    importlib.metadata.version = core_version
    sys.meta_path.insert(0, NoNumericalImports())
    assert not NUMERICAL.intersection(sys.modules)
    from typer.testing import CliRunner

    import crewplane.core.memory
    from crewplane.cli.app import app

    for module in pkgutil.iter_modules(crewplane.core.memory.__path__):
        importlib.import_module(f"crewplane.core.memory.{module.name}")
    for arguments in (["--help"], ["--version"], ["memory", "--help"]):
        result = CliRunner().invoke(app, arguments)
        assert result.exit_code == 0, result.output
    from importlib.resources import files

    from crewplane.artifacts.memory.asset_profile import resolve_release_profile

    for purpose in ("extraction", "recall"):
        assert (
            files("crewplane")
            .joinpath(f"resources/workflows/memory-{purpose}.task.md")
            .is_file()
        )
        assert (
            not files("crewplane")
            .joinpath(f"example_templates/workflows/memory-{purpose}.task.md")
            .is_file()
        )
    resource = files("crewplane").joinpath(
        "resources", "memory", "release-profile.json"
    )
    if resource.is_file():
        resolve_release_profile()
        profile = hashlib.sha256(resource.read_bytes()).hexdigest()
    else:
        try:
            resolve_release_profile()
        except ValueError as error:
            assert "lacks the authenticated memory release profile" in str(error)
            profile = "missing"
        else:
            raise AssertionError(
                "Resolved a release profile without a packaged resource"
            )
    project = Path(sys.argv[1]).resolve()
    preflight = exercise_preflight(project)
    if mode == "without_sqlite" and os.name != "nt":
        from crewplane.artifacts.memory.index import reusable_vectors, store_vectors
        from crewplane.core.memory.project import INDEX_PATH

        assert reusable_vectors(project, "0" * 64, "fixture") == {}
        assert not store_vectors(project, "0" * 64, ())
        assert not (project / INDEX_PATH).exists()
    assert not NUMERICAL.intersection(sys.modules)
    print(
        json.dumps(
            {
                "mode": mode,
                "distributions": distributions,
                "optional_imports": [],
                "release_profile_sha256": profile,
                "preflight": preflight,
            }
        )
    )


if __name__ == "__main__":
    main()
