"""Run one read-only review against a preconfigured Hexagon session."""

import os
import sys
import time
from uuid import UUID

from hexagon import Hexagon, HexagonError


def review() -> str:
    session = str(UUID(os.environ["HEXAGON_SESSION_ID"]))
    request = str(UUID(os.environ["REVIEW_ID"]))
    prompt = sys.stdin.read()
    if not prompt.strip():
        raise SystemExit("Empty review prompt")
    client = Hexagon.local(timeout=15)
    run = client.submit(session, prompt, request)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        result = client.run(run["id"])
        state = result["state"]
        if state == "completed":
            text = result["output"]["text"]
            if not isinstance(text, str) or not text.strip():
                raise SystemExit("Review returned no text")
            return text
        if state in {
            "failed",
            "cancelled",
            "waiting_approval",
            "waiting_authorization",
        }:
            raise SystemExit(f"Check run {run['id']} ({state}) in Hexagon")
        time.sleep(2)
    raise SystemExit(f"Review still pending. Inspect run {run['id']} before retrying.")


if __name__ == "__main__":
    try:
        print(review())
    except (HexagonError, KeyError, OSError, TypeError, ValueError):
        sys.exit("Check the session and original review ID before retrying.")
