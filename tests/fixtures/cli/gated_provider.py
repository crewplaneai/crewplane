"""Gate the first real provider process and record every invocation."""

import sys
import time
from pathlib import Path

first = "GATE_FIRST" in sys.stdin.read()
with Path("invocations").open("a", encoding="utf-8", newline="\n") as log:
    log.write("first\n" if first else "second\n")
if first:
    Path("first.started").touch()
    deadline = time.monotonic() + 30
    while not Path("release").is_file():
        if time.monotonic() > deadline:
            sys.exit(23)
        time.sleep(0.02)
elif Path("fail-second").exists():
    sys.exit(24)
print("PRIVATE_PROVIDER_LOG_MARKER")
