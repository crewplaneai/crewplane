import importlib.metadata as metadata
import json
import sys
from importlib.resources import files

import crewplane_ollama

import crewplane
from crewplane.cli import templates
from crewplane.version import SCHEMA_VERSION

print(
    json.dumps(
        {
            "origin": crewplane.__file__,
            "ollama_origin": crewplane_ollama.__file__,
            "ollama_version": metadata.version("crewplane-ollama"),
            "prefix": sys.prefix,
            "version": metadata.version("crewplane"),
            "interpreter": sys.executable,
            "python": sys.version,
            "schema_version": SCHEMA_VERSION,
            "dependencies": {
                d.metadata["Name"]: d.version for d in metadata.distributions()
            },
            "config_resource": templates.CONFIG_TEMPLATE.is_file(),
            "default_workflow_resource": templates.DEFAULT_WORKFLOW_TEMPLATE.is_file(),
            "library_resources": len(templates.discover_workflow_library_templates()),
            "memory_recall_resource": "{{var:memory_candidates}}"
            in files("crewplane")
            .joinpath("resources/workflows/memory-recall.task.md")
            .read_text(encoding="utf-8"),
            "memory_extraction_resource": "{{var:memory_evidence}}"
            in files("crewplane")
            .joinpath("resources/workflows/memory-extraction.task.md")
            .read_text(encoding="utf-8"),
        }
    )
)
