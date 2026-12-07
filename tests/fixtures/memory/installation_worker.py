"""Installer process used to establish crash/lock interleavings via pipes."""

import asyncio
import sys
from pathlib import Path

from crewplane.artifacts.memory.asset_installation import installation_transaction
from crewplane.artifacts.memory.asset_profile import ReleaseProfile


async def main():
    profile = ReleaseProfile.model_validate_json(Path(sys.argv[1]).read_bytes())
    print("attempting", flush=True)
    async with installation_transaction(profile, Path(sys.argv[2])) as generation:
        (generation / "partial").write_bytes(b"not published")
        print("locked", flush=True)
        sys.stdin.readline()
    print("done", flush=True)


asyncio.run(main())
