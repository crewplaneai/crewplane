# Reconnect to a remote review

What happens if you press Ctrl-C while another service is reviewing a file?
Crewplane stops the local command. The remote worker may still be running.
This example uses a single generic provider and an existing Hexagon session.
A second invocation with the same input and request ID reads the original run.

Use a disposable project with a local Hexagon control plane and a dedicated
text-output session. Put the following file in the **remote** workspace as
`delivery.py`. Give the reviewer read-only access.

```python
# Case delivery-17
def fee(total):
    return 0 if total > 500 else 40
```

## Set up one node

Run `crewplane init` in the scratch project. Copy [review.py](review.py)
to `.crewplane/review.py`. Install the SDK in a separate environment.
The session already selects the model.

```sh
python3 -m venv .crewplane/sdk
.crewplane/sdk/bin/python -m pip install 'https://github.com/NexusFox88/Hexagon/releases/download/sdk-v0.2.1/hexagon_agent_sdk-0.2.1-py3-none-any.whl#sha256=d8d050603d21a1d3773ff6adac45cfaff4c532291afa84f958427e1f18a58c81'
export HEXAGON_SESSION_ID='<session UUID>'
export REVIEW_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
```

Keep both IDs for recovery. Use one review ID per logical request, never a
shared value for multiple nodes. Keep the virtual environment out of Git.

Replace the scratch project's `.crewplane/config.yml` with the following.

```yaml
version: "1.0"
agents:
  remote:
    provider_kind: generic
    cli_cmd: [".crewplane/sdk/bin/python", ".crewplane/review.py"]
    model_arg: null
    prompt_transport: stdin
    max_retries: 0
settings:
  integrations:
    invoker:
      implementation: cli
    ui:
      implementation: none
    artifacts:
      implementation: filesystem
```

Save this as `.crewplane/workflows/review.task.md`.

```markdown
---
schema_version: "1.0"
name: Check the delivery threshold
nodes:
  - id: review.boundary
    mode: parallel
    providers: [remote]
---

## review.boundary

Read delivery.py in the remote workspace. Delivery is free on orders of
500 or more. Which comparison is wrong? Give the smallest correction
and one boundary test. Include the case ID from the file in your answer.
Leave all files unchanged.
```

## Interrupt and inspect

```sh
crewplane validate .crewplane/workflows/review.task.md
crewplane run --tasks .crewplane/workflows/review.task.md
```

Once the remote run is active, press Ctrl-C. Run the same command again
with the same IDs and input. Crewplane creates a new local execution record.
Check that the remote session still has one run and the new local result
contains the case ID and the correction `total >= 500`.

If a previous execution already published the result, Crewplane can detect
the identical context and stop locally. Read the existing result first.

A lost response leaves the outcome uncertain. Never issue a fresh ID merely
because the local process stopped. If the input changed, inspect the original
run first. Resolve approvals in Hexagon. Close the scratch session when done.
