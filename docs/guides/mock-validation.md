# Mock Validation

Use the `mock` invoker to exercise workflows without provider CLI calls,
network latency, provider accounts, API keys, or provider spend. New
`crewplane init` projects use mock execution by default.

## When To Use Mock

Use mock execution to:

- confirm installation
- validate workflow shape
- test imports and template references
- demonstrate artifact layout
- simulate provider failure and resume behavior

Mock output proves orchestration behavior, not model quality.

## Config

```yaml
settings:
  integrations:
    invoker:
      implementation: "mock"
      options:
        output_mode: "lorem"
        seed: 42
        delay_seconds: 0.25
        observation_delay_seconds: 5
```

`crewplane validate`, `crewplane run --dry-run`, and `crewplane run` can all use
the mock invoker. A `crewplane run` using the mock invoker is still a real
Crewplane run: it writes normal run artifacts and exercises orchestration,
skip/resume, and result handling. The content is deterministic mock output, not
model output from a provider CLI.

When mock is active, `crewplane run` prints:

```text
Mock invoker active: no provider CLI commands will be started.
```

### Provider Reasoning

Workflows can retain provider `reasoning` values when switching to the built-in
mock invoker, including in foreach child workflows. Mock accepts valid reasoning
tokens for any configured provider kind and ignores them during invocation. It
skips provider executable discovery, availability probes, and native reasoning
conflict checks, so provider CLIs do not need to be installed.

Workflow syntax, provider references, graph structure, templates, workspace
policy, and foreach bounds still undergo normal validation. The selected mock
integration must also have valid mock options; remove CLI-only invoker options
when switching integrations.

Crewplane preserves the authored values as `requested_reasoning` in compiled
provider records and invocation events, and shows them in dry-run output.
Reasoning remains part of workflow identity: changing a value prevents reuse of
the previous signature for duplicate skips or resume, even though mock output
does not use that value. This metadata records the request, not an applied mock
setting. Custom invokers remain ineligible for first-class reasoning.

## Output Modes

- `lorem`: deterministic generated output. For non-reviewer invocations with
  `findings: true`, it also emits deterministic findings content.
- `echo`: returns the rendered prompt for ordinary executor calls. Reviewers
  return a structured no-findings review contract.
- `file`: reads deterministic fixture files from `output_dir`.

When `output_mode: "file"` is used, `output_dir` is required.

### Project Memory in Mock Mode

In `lorem` and `echo` modes—and in `file` mode when no fixture matches and
`strict_file_mode` is `false`—the built-in mock memory tasks return valid
**empty** results:

- The internal `recall` task returns empty selections (`section_ids: []`) for
  every target, so participating nodes run without recalled lessons.
- The internal `extract` task returns an empty lesson list (`lessons: []`), so
  learning completes with no new proposals.

This is expected in mock mode and does not mean recall or learning is broken.
To test non-empty recall or proposed lessons without calling a real provider,
set `output_mode: "file"` and add fixtures in `output_dir` for the `recall` and
`extract` nodes. For example, for `project-memory-example.task.md` (which has
an executor `t0` and a reviewer `t1` in `assess`), create
`<output_dir>/recall.md`:

````markdown
```crewplane-memory-recall
{"schema_version":"1.0","selections":[
  {"target_id":"t0","section_ids":["m0"]},
  {"target_id":"t1","section_ids":[]}
]}
```
````

Every target supplied in the recall prompt must appear **exactly once** in
`selections` (use `[]` for roles that should receive no lessons); omitting or
repeating a target rejects the entire recall response. Target IDs (`t0`, `t1`,
...) follow the original role indices and can contain gaps when an intermediate
role is ineligible. Section IDs (`m0`, `m1`, ...) match the candidate lessons
offered in the recall prompt. Add `<output_dir>/extract.md` with a fenced
`crewplane-memory-candidates` JSON block to exercise proposed lessons and
saving.

## Advanced Mock Testing

### File Fixtures

File mode searches fixture paths from most specific to least specific. For a
review-loop invocation, common candidates are:

```text
<output_dir>/<node_id>/review-audit-round-<audit_round>/<task_id>_round<round>.md
<output_dir>/<node_id>/review-audit-round-<audit_round>/<role>-round-<round>.md
<output_dir>/<node_id>/review-audit-round-<audit_round>/<task_id>.md
<output_dir>/<node_id>/review-audit-round-<audit_round>/<role>.md
<output_dir>/<node_id>/review-audit-round-<audit_round>/default-<role>.md
<output_dir>/<node_id>/<task_id>_round<round>.md
<output_dir>/<node_id>/<role>-round-<round>.md
<output_dir>/<node_id>/<task_id>.md
<output_dir>/<node_id>/<role>.md
<output_dir>/<node_id>.md
<output_dir>/default-<role>.md
<output_dir>/default.md
```

A fixture can have a sibling `.mutations.json` sidecar. `mutations` write under
the invocation output directory. `workspace_mutations` write under the
invocation working directory after workspace validation.

```json
{
  "required_prompt_contains": ["Implement the change"],
  "workspace_mutations": [
    {"path": "src/example.py", "content": "print('mocked')\n"}
  ]
}
```

### Strict File Mode

`strict_file_mode: true` makes missing fixtures fail instead of falling back to
generated mock output.

### Failure Selectors

Use `fail_when` to simulate failures:

```yaml
settings:
  integrations:
    invoker:
      implementation: "mock"
      options:
        fail_when:
          - node_id: implement
            provider: codex
```

Supported selector keys are `node_id`, `task_id`, `provider`, `role`,
`audit_round_num`, and `round_num`.

## Next

Continue to [Troubleshooting](troubleshooting.md) to debug command, provider,
template, skip/resume, workspace, or cleanup failures.

Or return to the [Guides](../index.md#guided-tutorial-track).
