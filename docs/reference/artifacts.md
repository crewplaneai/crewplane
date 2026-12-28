# Artifacts Reference

Crewplane writes project-local state under `.crewplane/`.

For human inspection, start with
[Inspecting Run Records](../guides/inspecting-artifacts.md). Use this reference
when you need exact paths, stable workflow template keys, or skip/resume
metadata.

| Need | Start with |
| --- | --- |
| Human run overview | `execution-stages/<run-key>/logs/summary.md` |
| Event timeline | `execution-stages/<run-key>/logs/events.ndjson` |
| Skip/resume evidence | `execution-stages/<run-key>/manifests/run.json` |
| Final node outputs | `execution-results/<run-key>/` |

![Run-record tree showing `.crewplane/execution-stages/<run-key>` for logs, preflight, manifests, and node artifacts, and `.crewplane/execution-results/<run-key>` for final outputs and findings.](../images/run-records/run-record-tree.png)

Stage directories contain run-local logs, preflight bundles, manifests, and node
artifacts. Result directories contain consolidated outputs, findings, and
generated files intended for inspection or downstream handoff.

## Root Layout

```text
.crewplane/
  config.yml
  workflows/
  preflight/
    fingerprint.key
  locks/
  memory/
    MEMORY.md
  cache/
    memory-index.sqlite3
  execution-stages/
  execution-results/
```

The output directories are hyphenated:

- `.crewplane/execution-stages/`
- `.crewplane/execution-results/`

## Stage Runs

Each non-dry `crewplane run` allocates:

```text
.crewplane/execution-stages/<run-key>/
.crewplane/execution-results/<run-key>/
```

`<run-key>` is the filesystem directory name for one run. It has the shape
`<workflow-id>-<run-id>`, for example
`single-agent-review--5e34bc54c79a-20260629-202539`.

Stage run contents can include:

```text
logs/events.ndjson
logs/summary.md
preflight/execution-plan.json
preflight/memory-selection.json
preflight/dependency-graph.json
preflight/manifest.json
preflight/metadata.json
preflight/render-plans.json
preflight/execution-bundle.json
preflight/runtime-config-snapshot.json
preflight/static-resources.json
preflight/static-files/*
preflight/summary.md
preflight/token-catalog.json
manifests/run.json
manifests/completion.json
manifests/memory/evidence.json
manifests/memory/extraction.lock
manifests/memory/extraction.json
manifests/nodes/*.json
manifests/review-checkpoints/*.json
<node-id>/logs/<provider>/*.log
<node-id>/review-state/review-loop-status.json
<node-id>/review-state/checkpoints/workspaces/*.json
<node-id>/workspace-state*.json
<node-id>/workspace-setup/*.log
<node-id>/workspace-setup/*.json
<node-id>/workspace-bundles/*.bundle
<node-id>/resume-source.json
workspace-exports/*.json
```

Exact files depend on node mode and enabled features. Workspace files are
present only for Workspace isolation runs.

For review-loop nodes, `review-loop-status.json` records the executor and
reviewer outputs selected when the loop ends. Each entry identifies the
provider, task, role, audit round, local round, relative path, file size, and
SHA-256 digest. A selected copy seeded from an earlier audit also records
`producer_audit` and `producer_round` so the original invocation retains
selection priority. Crewplane verifies both the status details and the
referenced files before building the final node artifacts. If verification
fails, the node fails.

## Results

Consolidated node artifacts are written under the matching result directory:

```text
.crewplane/execution-results/<run-key>/<node-id>-result.md
.crewplane/execution-results/<run-key>/<node-id>-findings.md
.crewplane/execution-results/<run-key>/generated-files/<stage>/<task>/...
```

Node result filenames use safe, bounded names derived from node IDs. Findings
files are present for nodes that declare `findings: true`. Generated-file
artifacts are present when Crewplane detects provider-created files that should
be copied into the result tree.

Generated-file ownership depends on the workspace boundary:

- In an isolated managed workspace, Crewplane owns the workspace for the
  invocation and may capture filesystem changes.
- In the shared project root, Crewplane captures only files explicitly listed
  by the provider under a `## Generated Files` section and verified by Git as
  changed since the invocation began. Without a usable Git baseline,
  generated-file capture fails closed.

Snapshot capture limits and snapshot copy failures do not invalidate an
otherwise successful provider result. Crewplane preserves the result, captures
accepted files, emits an `artifact_capture_partial` or
`artifact_capture_failed` runtime-log event, and records rejected-file metadata
in the generated-file snapshot metadata. Rejection metadata keeps the exact
`rejected_file_count` while bounding detailed `rejected_files` records to 100;
`rejected_files_truncated` reports whether details were omitted. If later
publication into the consolidated result tree fails, Crewplane omits the failed
generated-file link, preserves the consolidated result, and emits a
`stage_finalize_warning` event.

Consolidated result and findings Markdown uses human-readable section headings.
Stable provider task IDs remain in stage artifact filenames, logs, manifests,
and review-loop state.

## Stable Keys And Filenames

Workflow template keys are the stable interface for downstream nodes.
Human-readable result filenames are stable enough to inspect, but code should
prefer workflow template keys or manifest descriptors.

Provider log filenames, task IDs, and review-loop state files are implementation
details for debugging and support.

## Preflight Files

The root `.crewplane/preflight/fingerprint.key` stores the fingerprint key used
for stable secret fingerprints when it can be persisted. Each executed run also
writes a run-local `preflight/` directory. Preflight compiles static resources,
render plans, dependency edges, token catalog entries, provider records, runtime
config snapshots, and the `workflow_signature`.

Runtime execution consumes compiled preflight artifacts and same-process secret
handles. It does not re-read original `{{file:...}}` source paths.

For memory-enabled workflows, `preflight/execution-plan.json` has a separate
16 MiB limit, even when project memory is empty.
If the plan exceeds the limit, reduce the workflow or recalled memory.

## Project memory

Crewplane discovers UTF-8 `.md` files under `.crewplane/memory/`, including
nested topic files. Files must be regular files with one link; symbolic and
hard links are not supported.

### Excluded filenames and paths

- Path components cannot end in a dot or space, use Windows device names, or
  contain control characters or `< > : " \ | ? *`.
- Components starting with `.`, `~`, or `#`, or ending with `~` or `#`, are
  excluded.
- Case-insensitive names containing `secret`, `token`, `password`, `passwd`,
  `api_key`, `api-key`, `apikey`, `credential`, or `private` are excluded.
- Case-insensitive dot-separated components matching `backup`, `backups`,
  `cache`, `reports`, `execution-results`, `execution-stages`, `archive`,
  `archives`, `operations`, `tmp`, `temp`, `drafts`, `bak`, `swp`, or `orig`
  are excluded.
- `summary.md` and `memory-learning.md` are excluded.
- Excluding a directory excludes all files inside it.

### File locations

| Location | Contents |
| --- | --- |
| `.crewplane/memory/MEMORY.md` and allowed topic Markdown | Current editable project lessons |
| `.crewplane/cache/memory-index.sqlite3` | Disposable derived local search cache |
| `.crewplane/memory-state/permissions.json` | Private local permissions for current automatic-edit revisions |
| `.crewplane/execution-stages/<run>/preflight/memory-selection.json` | Frozen recall selections and completion status |
| `.crewplane/execution-stages/<run>/manifests/completion.json` | Completion proof for participating and selector runs |
| `.crewplane/execution-stages/<run>/manifests/memory/` | Retained run evidence (`evidence.json`) and extraction attempt bookkeeping |
| `.crewplane/execution-stages/<run>/logs/summary.md` | Execution summary, complete proposals, and dispositions |
| `.crewplane/execution-results/<run>/memory-learning.json` | Learning receipt: proposals, save outcomes, counts, and permission issues |
| `.crewplane/execution-results/<run>/memory-write.json` | Write journal of expected and observed publication digests for this attempt |

### Limits and automatic filing thresholds

| Scope | Limit or threshold |
| --- | --- |
| Source Markdown corpus | 16 MiB total source bytes; 32 MiB expanded preparation budget |
| Per-file Markdown parser bounds | 65,536 lines; 131,072 inline markup units; 4,096 HTML attributes per tag |
| Compiled plan (`preflight/execution-plan.json`) | 16 MiB for memory-enabled workflows, even when memory is empty |
| Recall request and delivery | Up to 32,000 characters per static file input; 32,000 serialized candidate characters before local shortlisting; 128,000 total prompt characters; up to 5 bullets and 8,000 rendered characters per role by default |
| Local permissions file (`permissions.json`) | 1 MiB regular, single-link file in a real directory |
| Automatic topic filing (root `MEMORY.md`) | Moves permitted bullets with a verified topic to an unambiguous existing topic file at any size; splits into a new topic file when `MEMORY.md` has at least 20 bullets or more than 12,000 characters and at least 4 bullets share the topic |
| Automatic topic filing (non-root topic file) | Moves bullets only when the file exceeds 28,000 characters (creating a new topic file also requires at least 4 bullets sharing the verified topic) |
| Retained evidence sources | Up to 16 MiB per verified UTF-8 invocation output; 64 KiB node-state metadata cap |

### Local permissions, receipts, and journals

`.crewplane/memory-state/permissions.json` stores one active checkout scope,
the memory directory identity, and entries for exact bullet revisions Crewplane
is permitted to update or file. Line shifts alone preserve permission; editing
the bullet, its enclosing heading, or introductory prose makes the revision
stop matching, and Crewplane permanently retires the entry once an enabled
learning pass observes and persists that loss (restoring the original text
before a pass confirms the loss can leave the entry active; deleting
`permissions.json` protects all existing bullets from automatic guidance
replacements and moves immediately, though filing another newly permitted
bullet can still repair incoming Markdown link targets). If new entries
exceed the 1 MiB limit after retiring lost or ambiguous entries, Crewplane
keeps existing valid entries and reports omitted grants. Never commit this file
or restore an older copy; see
[Local permissions and filing](../guides/project-memory.md#local-permissions-and-filing).

`memory-learning.json` (format 2) records proposal IDs, add or update actions,
comparisons, exact targets, save outcomes, verification source (`independent`,
`agent_reported`, or omitted for policy decisions without required checks), and
permission issues. `crewplane memory report` reads the retained receipt
(`memory-learning.json`) and run summary (`logs/summary.md`) strictly
read-only, and earlier runs never authorize new edits. `memory-write.json`
records per-operation file digests and observed readbacks; `crewplane memory
report` does not read it, so inspect `memory-write.json` directly on disk when
investigating interrupted writes.

## Manifests

Run and node manifests record status, artifact descriptors, workflow identity,
`workflow_signature`, resumed nodes, the source of reused review checkpoints,
and Workspace descriptors when applicable.

A successful memory-enabled node also retains `memory_outputs` descriptors in
its node state for each executed invocation (task, role, audit and local round,
path, size, SHA-256 digest, and whether finalization selected it). For
reviewers, the descriptor binds both the normalized Markdown used by execution
and the original `.raw.txt` answer used by learning. Recovery copies, seeds,
restored work, and synthetic failures supply no new answers. Missing eligible
history or omitted descriptors prevent extraction.

### Memory evidence

- **`preflight/memory-selection.json`** records the final `workflow_signature`,
  whether recall completed (`memory_recall_completed`), and each frozen
  selection (including empty ones). Literal `foreach` roles include their
  zero-based `item_index`; runtime-generated collections share template-role
  selections. Completed empty recall and failed recall produce distinct
  signatures, and execution, duplicate lookup, and resume verify this receipt
  against the frozen plan.
- **`manifests/memory/evidence.json`** records the parent run identity, frozen
  task scope, recalled revisions, execution qualifications, review status,
  selected and unselected agent answers, captured check observations, omissions,
  and packet digest. Answers are ordered by expanded-plan order, audit round,
  local round, executor before reviewer, and provider declaration order.
  Crewplane reverifies retained sources before reusing a packet.
- **Captured checks in `logs/events.ndjson`:** For supported providers (such as
  the built-in Codex CLI integration), `invocation_finished` events can include
  captured test observations (result, aggregate counts, and normalized test
  identifiers) from the accepted attempt. Crewplane uses focused passing
  observations to verify test-backed replacements independently; unresolved
  failures, skips, or incomplete capture (`check_capture_incomplete`) block
  independent verification until a later phase records a clean focused pass.
  When a new compatible fix relies on an agent’s quoted outcome instead of an
  independent captured test, the learning receipt marks `verification` as
  `agent_reported`.

Terminal fields in `manifests/run.json` depend on the run status. Failed and
cancelled runs include a nonblank reason, while successful runs include neither
a failure nor cancellation reason. For resumed runs, the manifest records the
source run together with the work restored from it. `resumed_nodes` lists only
successful nodes. `resumed_review_checkpoints` separately records each node's
`source_audit`, `source_local_round`, `source_phase`, and immediate `resume_origin`.
A node appears in only one collection. Source-run fields are present when either
collection has entries. Crewplane adds entries after restoring their files.

At the end of a run, Crewplane finishes required post-run work and updates the
event log and summary before recording the terminal status in
`manifests/run.json`. It releases the run lock only after writing the manifest.
A terminal manifest therefore indicates that normal finalization completed.

If Crewplane stops before finalization completes, a later run with the same
workflow identity and signature can recover the stale lock. Recovery preserves
a recorded terminal outcome when it can verify that outcome. Otherwise, it
marks the interrupted run as cancelled with `stale_lock_recovered`. The event
log and summary may be incomplete or show the last state written before the
interruption.

Corrupt or untrusted manifests are treated as unusable history for skip/resume
decisions.

Duplicate skip decisions reuse a previous successful run only when the recorded
`workflow_signature`, node states, results, findings, retained generated files,
sizes, digests, containment, and dependency closure are usable. Crewplane
searches older matching successes if the newest success is incomplete or
corrupt. Resume uses the same checks before copying successful node results and
review checkpoint files from one failed or cancelled run into a new run.
`crewplane run --force` bypasses both behaviors and records a new run.

Atomic artifact publication propagates file-data, replacement, and supported
directory-sync failures. Crewplane suppresses only platform errors that
explicitly mean directory synchronization is unsupported, so an integrity
failure is not reported as a successful publication.

## Logs

Provider logs are captured when
`settings.integrations.artifacts.options.log_cli_output` is `true`. Run-level
events and summaries are written under the run `logs/` directory.

## Downstream Artifact Keys

Workflow prompts can reference upstream artifacts with:

- `{{node.output}}`
- `{{node.findings}}`
- `{{node.output_path}}`
- `{{node.findings_path}}`
- `{{node.output_size}}`
- `{{node.findings_size}}`
- `{{node.output_sha256}}`
- `{{node.findings_sha256}}`

## Foreach Expansions

Each `foreach` group records its collection and expansion under:

```text
.crewplane/execution-stages/<run-key>/preflight/expansions/<safe-group>/
  items.json
  items/0.json
  items/1.json
  expansion.json
```

`items.json` contains the collection; each numbered file contains one item.
`expansion.json` marks a completed expansion. A partial bundle cannot authorize
child execution.

A successful group writes raw JSON at its compiled result locator, normally
`.crewplane/execution-results/<run-key>/<group>-result.md`. Each array entry has
`index`, the original `item`, and terminal `results` in child order. Each result
has `local_node_id`, concrete `node_id`, and `output` plus optional `findings`
descriptors. A descriptor contains `path` relative to the group result file's directory,
`size_bytes`, and `sha256`. An empty collection produces exactly `[]`. The group
index is an output artifact, never a findings artifact. Normal downstream prompt
budgets still apply.

Skip, resume, summaries, workspace export, and cleanup use the recorded expansion.
Invalid expansion evidence can prevent reuse or cause cleanup to refuse removal.

Resume copies eligible bundles into a fresh run before successes and selected
review checkpoints. Reuse requires valid original group prerequisites and
matching collection/shared caller artifacts. A prerequisite rerun invalidates
the group's expansion, successes, and open checkpoints. Corrupt child-only
results invalidate their dependency closure while eligible siblings remain
reusable. Missing group output can be rejoined from completed children. Skipping
a successful run requires the entire effective graph, including empty-group
completion, to remain valid.

Generated checkpoints retain normal phase recovery and evidence checks. If a
selected checkpoint cannot be restored, the fresh run fails before provider
calls. `--force` bypasses expansion, success, and checkpoint reuse and
regenerates the collection and all children.
