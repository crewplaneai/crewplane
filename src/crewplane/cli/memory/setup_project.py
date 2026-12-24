"""Initialize editable project Markdown and read optional memory delivery settings."""

import os
from pathlib import Path

from pydantic import ValidationError
from yaml import YAMLError

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.artifacts.memory.snapshot import directory_identity, memory_directory
from crewplane.core.config_errors import model_error_message, yaml_error_message
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT, MEMORY_TITLE
from crewplane.core.memory.settings import MemorySettings
from crewplane.core.yaml_loader import load_yaml_unique

CONFIG_LIMIT = 4 * 1024**2


def initialize_directory(root: Path) -> Path:
    path = root / MEMORY_ROOT / MEMORY_FILE
    with memory_directory(root, create=True) as fd:
        expected = directory_identity(os.fstat(fd))

        def verify_directory() -> None:
            with memory_directory(root) as current:
                if directory_identity(os.fstat(current)) != expected:
                    raise ValueError("Memory directory changed during setup.")

        def validate_existing() -> None:
            read_contained_bytes(
                root, f"{MEMORY_ROOT}/{MEMORY_FILE}", 16 * 1024**2
            ).decode("utf-8")
            verify_directory()

        try:
            validate_existing()
        except FileNotFoundError:
            try:
                guarded_write_bytes(
                    fd,
                    MEMORY_FILE,
                    f"# {MEMORY_TITLE}\n".encode(),
                    False,
                    verify_directory,
                )
            except FileExistsError:
                validate_existing()
    return path


def read_memory_settings(root: Path) -> MemorySettings:
    try:
        payload = read_contained_bytes(root, ".crewplane/config.yml", CONFIG_LIMIT)
    except FileNotFoundError:
        return MemorySettings()
    try:
        config = load_yaml_unique(payload.decode("utf-8"))
    except YAMLError as error:
        raise ValueError(yaml_error_message(error)) from None
    if not isinstance(config, dict) or not isinstance(
        settings := config.get("settings", {}), dict
    ):
        raise ValueError("Project config and settings must be YAML mappings.")
    try:
        return MemorySettings.model_validate(settings.get("memory", {}))
    except ValidationError as error:
        raise ValueError(model_error_message(error, MemorySettings)) from None


def require_memory_enabled(root: Path) -> MemorySettings:
    settings = read_memory_settings(root)
    if not settings.enabled:
        raise ValueError(
            "Project memory is disabled. Set settings.memory.enabled to true "
            "in .crewplane/config.yml."
        )
    return settings
