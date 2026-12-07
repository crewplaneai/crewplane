"""Run the installed client's scorer with the managed interpreter's dependencies."""

import runpy
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path

if __name__ == "__main__":
    # Resolve only Crewplane from this installation. Adding its site-packages
    # to sys.path would also expose the client's unpinned numerical libraries.
    spec = PathFinder.find_spec("crewplane", [str(Path(__file__).resolve().parents[3])])
    if spec is None or spec.loader is None:
        raise ImportError(
            "Cannot locate the Crewplane package that supplied the scorer."
        )
    package = module_from_spec(spec)
    sys.modules["crewplane"] = package
    spec.loader.exec_module(package)
    runpy.run_module("crewplane.cli.memory.scorer", run_name="__main__")
