"""Exercise real extraction and learning after a parent output pipe closes."""

import asyncio
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from crewplane.artifacts.memory.reports import read_outcome
from crewplane.cli.memory import extraction
from crewplane.cli.memory.learning import learn_from_run
from tests.helpers.memory_runtime import setup_parent, write_extraction

root = Path(sys.argv[1])
with redirect_stdout(StringIO()):
    config, parent, packet, fixtures, _ = setup_parent(root)
write_extraction(fixtures, packet)
execute = extraction.execute_workflow_run


async def pause_at_child(*args, **kwargs):
    print("child starting", flush=True)
    assert sys.stdin.readline() == "continue\n"
    return await execute(*args, **kwargs)


with patch.object(extraction, "execute_workflow_run", pause_at_child):
    asyncio.run(learn_from_run(config, parent, Console()))
receipt = read_outcome(parent.results_dir)
assert parent.can_learn
assert receipt is not None and receipt.extraction_status == "succeeded"
assert receipt.proposals[0].disposition == "saved"
assert receipt.terminal_delivery == "failed"
assert "terminal finalization" in receipt.delivery_errors
