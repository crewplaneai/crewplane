# Running Workflows

Before the commands, the thing you run is a workflow file. A Crewplane
workflow is a `.task.md` Markdown file with YAML frontmatter at the top and one
prompt section for each provider-backed node:

```markdown
---
schema_version: "1.0"
name: "Review Then Summarize"
nodes:
  - id: inspect
    mode: parallel
    providers: ["mock"]
    findings: true
  - id: summarize
    mode: sequential
    providers: ["mock"]
    needs: ["inspect"]
---

## inspect
Review the repository and write the highest-risk findings.

## summarize
Summarize the result from {{inspect.output}} for the final report.
```

The frontmatter declares the DAG: nodes, providers, and dependency edges. The
matching `## <node-id>` sections are the prompts Crewplane sends to the selected
providers.

## Run The Basic Flow

When you are still editing a workflow, run validation as a separate check to
catch workflow, config, provider, and template problems before execution starts.

```bash
crewplane validate
```

Then preview the execution plan:

```bash
crewplane run --dry-run
```

When the plan looks right, run the workflow. `crewplane run` checks the workflow
and provider setup before starting the workflow's tasks.

```bash
crewplane run
```

If Crewplane prints a `Reconnect:` command, save it. You can use it to
[return to the same run](watch-runs-live-and-inspect-results.md#detach-and-reconnect)
after a disconnect.

## Preflight Lifecycle

Preflight checks the workflow and its settings before its tasks start.
These checks help Crewplane decide whether to reuse earlier results or resume
unfinished work.

`crewplane validate`, `crewplane run --dry-run`, and `crewplane run` all perform
these workflow checks.

For real execution, the runtime consumes the compiled preflight plan and bundle.
It does not reparse prompt templates or reread original `{{file:...}}` paths.

![Preflight lifecycle diagram showing validate stopping after diagnostics, dry-run printing a history advisory, and real runs choosing duplicate skip, resume, or new execution with --force.](../images/workflows/preflight-skip-resume.png)

The lifecycle is:

- Compile the preflight plan.
- Compute the `workflow_signature`.
- For real runs, check filesystem history for a matching success or resumable
  partial run.
- Run providers, skip duplicate work, or restore saved work from an earlier run.
- Write manifests and results so the decision is inspectable later.

Use `--force` when you want Crewplane to create a new run with a new run ID and
rerun selected nodes instead of using duplicate skip or resume.

## What Preflight Compiles

Preflight resolves the composed workflow into:

- execution order
- execution nodes
- render plans
- static file resources
- workspace source metadata
- workspace file locators
- token catalog entries
- dependency edges
- provider records
- redacted runtime config snapshot
- effective runtime config signature
- value fingerprints
- frozen role-specific project-memory selections, when opted in
- fingerprint metadata
- `workflow_signature`

Preflight diagnostics are emitted before runtime execution. A failed real-run
preflight writes failure artifacts so the run remains inspectable.

## What Happens On The Second Run

By default, Crewplane may skip a run when it finds an earlier success with the
same tracked inputs. After a failed run, it may reuse completed steps. Use
`crewplane run --force` to run the whole workflow from the beginning once.

## Project And Workflow Selection

`crewplane validate`, `crewplane run` (including `--dry-run`), and
`crewplane cleanup workspaces` search for `.crewplane/config.yml` in the
current directory, then each parent directory, nearest first. A bare
`.crewplane/` directory is not a project marker, and Git boundaries do not
stop the search.

The first present config entry selects the project. A directory, broken
symlink, unreadable file, malformed YAML, or invalid config there is an error;
Crewplane does not fall back to a parent project's config. If no marker is
found, run `crewplane init` in the intended project root or supply `--config`.

An explicit `--config` bypasses discovery. Relative config paths start from
the directory where you invoke the command; `~` expands to your home
directory. The selected config's canonical target determines the project root:
its parent, or its grandparent if the parent is named `.crewplane`. Config
symlinks therefore use the target's project, and a symlinked working directory
follows canonical ancestry.

### Default Discovery

When no workflow path is supplied, `validate` and `run` require exactly one
top-level `*.task.md` entry in the selected project's `.crewplane/workflows/`.
It must be a readable file. Fresh projects contain:

```text
.crewplane/workflows/single-agent-review.task.md
```

Advanced examples under `.crewplane/workflows/example-templates/` are not
selected by default. If there are zero or multiple top-level candidates,
select one explicitly:

```bash
crewplane validate .crewplane/workflows/single-agent-review.task.md
crewplane run --tasks .crewplane/workflows/single-agent-review.task.md
```

### Path Bases And Visible Context

Relative workflow operands always start from the selected project root,
including `./` and `../`; there is no caller-directory fallback. Absolute
workflow paths and expanded `~` paths select that file without changing the
project. Use an absolute path to select a caller-local workflow.

After successful path selection, `validate`, `run`, and dry-run display the
selected context before loading or checking the workflow. For example:

```text
Crewplane project: /home/user/my-project
Config: .crewplane/config.yml
Workflow: .crewplane/workflows/single-agent-review.task.md
```

Paths inside the project are shown relative to it; external paths are absolute.
Runs from a descendant share the project's artifacts and skip/resume history
under its `.crewplane/`, without changing your working directory. Cleanup also
displays its selected project before reporting its scope.

`init`, onboarding, and saved-run inspection retain their current-directory
scope. Run saved-run commands from the project root to inspect these runs.

## Validate

```bash
crewplane validate [TASKS_FILE] --config .crewplane/config.yml
```

`validate` checks your workflow, settings, and the files and values used in
prompts. It does not run the workflow's tasks or save run files.

For CLI providers, validation also checks that the required CLI is available.
When you use the Ollama plugin, validation performs a liveness check on the
selected local model: it sends a short test prompt to confirm the model can
respond. This check does not use your workflow prompts.

If a check fails, see [provider setup](../getting-started/provider-setup.md).
The default mock setup from `crewplane init` does not need a provider CLI.

## Dry Run

```bash
crewplane run --dry-run --tasks .crewplane/workflows/single-agent-review.task.md
```

Dry-run prints the compiled execution plan and, with the filesystem artifact
backend, an advisory skip/resume decision based on existing manifests. It
invokes no providers, writes no run artifacts, and skips provider CLI
availability checks.

Expected advisory phrases include:

- `Resume advisory: would_execute_full_run`
- `Resume advisory: would_skip`
- `Resume advisory: would_resume <n> node(s) from <run-id> (nodes: <ids>)`,
  which lists successful nodes whose saved results can be reused
- `Review checkpoints: <n> checkpoint(s) from <run-id> (nodes: <ids>)`,
  which separately lists unfinished review loops that can continue; the
  successful-node count may be zero

## Run The Workflow

```bash
crewplane run
crewplane run --tasks .crewplane/workflows/single-agent-review.task.md
```

A non-dry run writes preflight/run artifacts, invokes the configured invoker,
records logs and manifests, and writes consolidated results.

Use:

- `--tasks` or `-t` to select a workflow.
- `--config` or `-c` to select config.
- `--force` to bypass same-signature skip and failed/cancelled-run resume.
- `--no-live` when you want a plain terminal run without the live dashboard.

Open [Inspecting Run Records](inspecting-artifacts.md) after a run to see the
summary, event timeline, manifests, stage outputs, and results.

## Command Reference

| Command | What it does |
| --- | --- |
| `crewplane validate` | Checks the workflow and provider setup; saves no run files. With the Ollama plugin, also performs a liveness check on the selected local model. |
| `crewplane run --dry-run` | Prints the compiled execution plan and skip/resume advisory without invoking providers or writing run artifacts. |
| `crewplane run` | Runs the selected workflow, saves run artifacts, and opens the dashboard when available. |
| `crewplane run --no-live` | Runs the selected workflow with plain terminal output instead of the live dashboard. |
| `crewplane run --tasks <file>` | Runs the workflow file you name instead of relying on default discovery. |
| `crewplane run --force` | Creates a new run with a new run ID, reruns selected nodes, and bypasses duplicate skip and resume. |

## Workflow IDs, Run IDs, And Run Keys

Crewplane records a workflow ID, a run ID, and a run key:

- The **workflow ID** identifies the workflow in artifact paths. Example:
  `single-agent-review--5e34bc54c79a`.
- The **run ID** is the per-attempt ID stored in manifests and printed by some
  resume messages. Example: `20260629-202539`.
- The **run key** is the filesystem directory name under
  `.crewplane/execution-stages/` and `.crewplane/execution-results/`. Example:
  `single-agent-review--5e34bc54c79a-20260629-202539`.
- The run key combines the workflow ID and run ID. Use the full run key anywhere
  these docs show `<run-key>`.

## Workflow Signature

Duplicate detection uses `workflow_signature`. The signature includes the
composed workflow, referenced workflow files, dependency graph, static file
content hashes, workspace file locator facts, relevant env/var/config
fingerprints, provider execution settings, artifact-scoped integration options,
and execution policy.

Observer-only UI settings do not determine the workflow signature. Branch-export
fields are intentionally excluded because they affect how verified workspace
results are exposed, not what providers run. The default workspace cache root is
excluded unless `settings.workspace.identity.include_cache_root` is `true`.
Presentation-only `log_level` is also excluded. Review-loop ceilings and
consensus policy participate only when the compiled plan contains a sequential
reviewer loop.

## Duplicate Skip

Crewplane can reuse a successful result when the workflow, inputs, and settings
match an earlier run. Provider checks still run before Crewplane skips the
workflow's tasks. With the Ollama plugin, this includes the liveness check on
the selected local model.

Evidence lives under:

- `.crewplane/execution-stages/<run-key>/manifests/run.json`, for example
  `.crewplane/execution-stages/single-agent-review--5e34bc54c79a-20260629-202539/manifests/run.json`
- `.crewplane/execution-results/<run-key>/`, for example
  `.crewplane/execution-results/single-agent-review--5e34bc54c79a-20260629-202539/`

The terminal phrase `Identical context detected` means Crewplane found a usable
same-signature successful run. The message names the prior run ID when
available; the matching artifact directory uses the full run key. It also
suggests `--force` when you want Crewplane to create a new run with a new run ID
and rerun the workflow.

Use `crewplane run --dry-run` to preview the advisory decision. Use `--force`
when you intentionally want to bypass both duplicate skip and resume.
Crewplane creates a new run ID and reruns the selected nodes.

## Resume

After a failure or cancellation, rerun `crewplane run` with the same workflow
and config, leaving out `--force`. Resume uses Crewplane's built-in filesystem
storage for run records and outputs.

Crewplane first checks for a reusable successful run with matching inputs and
settings. Otherwise, it can copy saved work from one matching failed or cancelled
run into a new run. It reuses verified results from completed nodes. Unfinished
nodes start again, except for review loops with a usable checkpoint.

### Review-loop checkpoints

Sequential review loops save progress in **checkpoints** after completed phases.
An executor phase produces or revises work; a reviewer phase checks it. If a
phase is interrupted or a provider error stops it, the entire phase runs again.
For example, when executors finish and save a checkpoint but reviewers are
interrupted, the next run reuses the executor outputs and calls all reviewers
again, including any that had already finished.

Resume keeps review results, feedback, attempt counts, and audit progress.
Rejected attempts still count toward the configured limits. If review rules or
required findings checks ended the loop in failure, Crewplane cannot reuse an
older checkpoint to bypass that failure.

If reviewing finished and only saving the results or cleaning up failed, a
checkpoint can retry those steps without calling providers again. Nodes that
depend on this result wait until the resumed node finishes successfully.

### When saved progress can be reused

The checkpoint's saved files must still be intact. For managed workspaces, this
includes workspace records and Git bundles containing the saved file history.
These can remain usable after temporary workspace folders are cleaned up. See
the [artifact reference](../reference/artifacts.md#stage-runs)
for their locations.

If providers worked directly in the project, its contents must match the state
recorded by the checkpoint. Concurrent work that makes this comparison unreliable
also prevents reuse. Resume does not undo changes in that project directory.

An unfinished loop with no usable checkpoint starts from the beginning. If
Crewplane selects a checkpoint but fails while restoring it, it reports an error
without automatically restarting that loop.

Use `crewplane run --dry-run` to preview which completed nodes and review
checkpoints can be reused. It writes no run files. Crewplane checks again when
the real run starts, so the decision can change. Use `--force` to bypass resume
and rerun every selected node.

Afterward, see [How to tell what happened](#how-to-tell-what-happened) to check
which work was restored.

## Decision Table

| When | What happens | What to run instead |
| --- | --- | --- |
| The same workflow already finished successfully with the same inputs and settings. | Crewplane reuses the saved result and skips the workflow's tasks. Provider checks still run; with the Ollama plugin, this includes a liveness check on the selected local model. | Run `crewplane run --force` to create a new run with a new run ID and rerun selected nodes. |
| A previous run failed or was cancelled. | Crewplane creates a new run, reuses validated successful nodes and review checkpoints, and restarts other incomplete nodes. | Run `crewplane run --force` to create a new run with a new run ID and rerun every selected node. |
| You run `crewplane run --dry-run`. | Crewplane prints the plan and skip/resume advisory only. It does not invoke providers or write run artifacts. | Run `crewplane run` to execute. |
| Provider settings, workflow files, templates, or referenced inputs changed. | Crewplane computes a different workflow signature, so older results for different inputs or settings are not reused as duplicates. | Usually no override is needed. Run `crewplane run --dry-run` to preview the decision; use `crewplane run --force` only to bypass matching history for the new signature. |

## How To Tell What Happened

Use these files first:

- `.crewplane/execution-stages/<run-key>/manifests/run.json`
- `.crewplane/execution-stages/<run-key>/logs/summary.md`
- `.crewplane/execution-stages/<run-key>/logs/events.ndjson`
- `.crewplane/execution-results/<run-key>/`

Fields and evidence to inspect:

- `workflow_signature` identifies the compiled context used for skip/resume.
- `resumed_nodes` records successful nodes restored from a prior failed or cancelled run.
- `resumed_review_checkpoints` records unfinished review loops restored from that
  run, including the audit, round, and phase they continued from.
- `resume_source_run_id` and `resume_source_run_key_name` point at the prior run
  when saved work was restored.
- `<node-id>/resume-source.json` appears inside resumed node stage directories.
- The terminal phrase `Identical context detected` means a same-signature
  successful run was reused.

## Run a Workflow More Than Once

Suppose a cleanup workflow should inspect the project again after making
edits. Without a repeat setting, if it has not run before and the first run
succeeds, you could run it twice like this:

```bash
crewplane run          # First run
crewplane run --force  # Run the whole workflow again
```

To do both runs with one command, add `repeat_force_run_count: 2` to the
workflow:

```markdown
---
schema_version: "1.0"
name: "Cleanup Workflow Example"
repeat_force_run_count: 2
nodes:
  - id: cleanup_example
    mode: sequential
    providers: ["codex"]
---

## cleanup_example
Inspect the current project and fix worthwhile cleanup candidates.
If nothing needs cleanup, report that result successfully.
```

Replace `codex` with a provider configured in `.crewplane/config.yml`.
Repeated runs require `settings.workspace.enabled: false` and no `worktrees`
declarations in this workflow or its imports, even if unused.

With this setting, one command performs both runs:

```bash
crewplane run
```

Crewplane applies `--force` to **both** runs, including the first. It runs even
if an earlier success could otherwise be reused. Adding `--force` to the
command does not increase the count.

Each run keeps the behavior of an ordinary `crewplane run --force`:

- Crewplane validates and runs the whole workflow from the beginning, without
  skipping an earlier success or resuming a failed run.
- It uses the current project files, including edits left by earlier runs.
  Before the next run, Crewplane reloads the workflow, its imports, and config.
- Each successful run has its own run ID and saved results. Crewplane finishes
  cleanup and releases its run lock before starting the next run.
- A successful run continues to the next, even if there is nothing to clean.
  A failed or cancelled run stops the remaining runs. Earlier results and
  project edits remain.

Crewplane reads the count when the command starts, so editing or removing it
does not change this command's total or workspace requirement. A new command
reads the count again. `--dry-run` previews only the first run and reports the
planned total. Validation and dry-run save no run files and do not start the
workflow's tasks. When using the Ollama plugin, validation still performs a
liveness check on the selected local model. Dry-run skips this check.

> [!TIP]
> This is a convenient way to run a workflow repeatedly, especially for cases like code audits, cleanup, and refactoring.

## Optional Project Memory

Workflows can recall project Markdown and save compatible new lessons. See
[Project memory](project-memory.md) for setup, learning reports, and provider exposure.

## Advanced: Artifact Backend

The built-in filesystem artifact backend is the supported backend for normal
non-dry runs. A custom artifact backend must implement the same port capabilities
for locks, skip/resume history, full-run output, and workspace lineage before it
can replace it.

## Next

Continue to [Watch Runs Live and Inspect Results](watch-runs-live-and-inspect-results.md)
to understand what you can watch while a workflow runs.

Or return to the [Guides](../index.md#guided-tutorial-track).
