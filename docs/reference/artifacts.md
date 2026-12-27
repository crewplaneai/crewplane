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
hard links are not supported. Path components must be safe relative names: they
cannot end in a dot or space, use Windows device names, or contain control
characters or `< > : " \ | ? *`. Components beginning with `.`, `~`, or `#`,
or ending with `~` or `#`, are excluded. Names containing `secret`, `token`,
`password`, `passwd`, `api_key`, `api-key`, `apikey`, `credential`, or `private`
are excluded, without regard to case.

Names with a dot-separated component matching `backup`, `backups`, `cache`,
`reports`, `execution-results`, `execution-stages`, `archive`, `archives`,
`operations`, `tmp`, `temp`, `drafts`, `bak`, `swp`, or `orig` are excluded,
without regard to case. `summary.md` and `memory-learning.md` are also excluded.
A disallowed directory excludes its contents. See [project memory](../guides/project-memory.md)
for editing and recovery.

| Location | Contents |
| --- | --- |
| `.crewplane/memory/MEMORY.md` and allowed topic Markdown | Current editable project lessons |
| `.crewplane/cache/memory-index.sqlite3` | Disposable derived search data |
| `.crewplane/memory-state/permissions.json` | Private local permissions for current revisions |
| `.crewplane/execution-stages/<run>/preflight/` | Frozen context, source fingerprints and selection receipts |
| `.crewplane/execution-stages/<run>/manifests/completion.json` | Completion evidence |
| `.crewplane/execution-stages/<run>/manifests/memory/` | Retained evidence and extraction attempt bookkeeping |
| `.crewplane/execution-stages/<run>/logs/summary.md` | Execution summary, complete proposals and their dispositions |
| `.crewplane/execution-results/<run>/memory-learning.json` | Learning outcome and delivery counts for successful or skipped extraction |
| `.crewplane/execution-results/<run>/memory-write.json` | Expected and observed publication fingerprints for this attempt |

The permission file holds one active checkout scope, the memory directory
identity and current entries. Each records the observed relative path, a
digest of the authored bullet with its scope, headings and bound references,
a unique issuance ID and an optional topic. A replacement can also retain
one digest identifying the replaced snapshot and target for reporting a
concurrent result. Line numbers locate bullets within a snapshot. A line
shift alone preserves permission.

This local file is limited to 1 MiB. Crewplane first removes permissions for
lost or ambiguous revisions. If new permissions do not fit, it keeps the
remaining entries and reports the omitted grants. The file must be a regular,
single-link file in a real directory. Never commit it or copy an old version
back. Restoring old permission state is unsupported. See the
[project memory guide](../guides/project-memory.md#local-permissions-and-filing)
for checkout scope and recovery.

Learning receipt format 2 records proposal IDs, add or update operations,
comparisons, exact targets, observed permission IDs, file fingerprints,
preparation and delivery revisions, save outcomes and permission problems.
The journal records the order of this attempt's file operations, expected
digests and observed readbacks. They support reporting and immediate
inspection of interrupted writes. Earlier runs never authorize a new edit or
filing operation. Crewplane never replays their writes.

The receipt and pending summary must both fit their read limits and be written
before a canonical write. A confirmed write remains confirmed if later summary
delivery or organization fails. A pending historical receipt records the state
before write confirmation. The `memory report` command reads these artifacts
without changing them, the canonical Markdown, the index or permissions.

## Manifests

Run and node manifests record status, artifact descriptors, workflow identity,
`workflow_signature`, resumed nodes, the source of reused review checkpoints,
and Workspace descriptors when applicable.

A successful memory-enabled node can also retain `memory_outputs`. Each
descriptor identifies an actual invocation by task, role, audit and local
round, including an initial review at round zero. It records the stage-relative
Markdown path, `size_bytes`, SHA-256 digest and whether finalization selected it.
For reviewers, `size_bytes` counts the normalized Markdown used by execution.
`raw_size_bytes` and `raw_sha256` bind the original `.raw.txt` answer used by
learning. Recovery copies, seeds, restored work and synthetic failures
supply no new answers. The 64 KiB node-state limit still applies. Missing
eligible history or omitted descriptors prevent extraction. A successful run
requires state for every fresh memory-enabled node, even when invocation
logs are unavailable. Crewplane uses the same node state to verify the run
identity and the result files.

### Memory evidence

`preflight/memory-selection.json` records the final workflow signature,
`memory_recall_completed` and each frozen selection, including empty ones.
Literal collection roles include their zero-based `item_index`. Generated
collections retain one selection per template role. Completed empty recall
and failed recall have distinct signatures. Execution, duplicate lookup and
resume verify this receipt against the frozen plan. The selector is a separate
memory-disabled workflow. Reuse requires its successful manifest, matching
inputs and verified output, and its own `manifests/completion.json` proof.

The selector receives `memory_tasks` with a shared `inputs` array and one
`targets` entry per eligible task and role. Each target lists its input
indexes in order. The `memory_candidates` array uses short section IDs local
to the request. A target without `candidate_ids` may use every supplied
lesson. An explicit empty list permits none. The frozen parent selections
use the original Markdown identities.

Selector history lookup rejects manifests over 16 MiB and node states over
64 KiB before decoding. These limits apply from the first discovery read.
Ordinary workflows retain their existing history limits.

`manifests/memory/evidence.json` retains the parent identity, task scope,
recalled revisions, execution qualifications, review status, selected and
unselected answers, checks, omissions and packet digest. Receipts follow
expanded-plan order, then audit, round, executor before reviewer and provider
declaration order. Each verified UTF-8 invocation source is limited to 16 MiB.
The packet can exceed 64 KiB. Crewplane verifies consolidated output and
declared findings separately and rechecks sources before reusing the packet.
The reconstructed evidence determines the saved packet's read limit. For
recall and extraction, Crewplane bounds the child plan read using the dispatched
inputs, the bounded manifest configuration and space for plan metadata. The
manifest and plan must agree on the runtime configuration snapshot. Its
effective signature must match both records and the compiled configuration.
The render plans and resolved token catalog must match the compiled inputs,
including each variable's value, ownership and number of occurrences.

Each `agent_output` includes the complete answer, coordinates, accepted
attempt when available, path and digest. Null `quote_spans` permits the
whole answer. Otherwise a replacement quotation must fit a single Unicode
range with an exclusive end. Only uniquely mapped verbatim review section
bodies qualify. Generated headings, verdicts, empty sections and unstructured
feedback cannot authorize a change.

The extraction child retains `memory_evidence` as an ordered JSON array of
`evidence_id` and `answer` pairs and `memory_context` as complete current
lessons with section IDs and paths. A recalled revision gets priority when its
path and authored revision digest match a unique current section. An unrelated
line shift preserves this priority and the child receives the current section ID.
Host observations and source bindings stay outside the prompt. Proposals
reference evidence by ID and binding so the learning receipt need not repeat
long answers.

An `invocation_finished` event in `logs/events.ndjson` can include `checks`
from the accepted attempt. The Codex adapter examines up to 8 MiB of structured
output with a 256 KiB limit per event. It retains up to eight observations
within 10 KiB. Each includes a result, aggregate test counts, up to eight
normalized test identifiers, the attempt and observation order. A single
focused selector can also supply `target_sha256`, a digest of the relative
path, class and test name. The adapter normalizes redundant separators and
`.` directories. Module, filtered, parameterized, multiple and unresolved
selectors cannot establish a focused pass. The `captured_check` receipt
binds each observation to the accepted invocation and event log digest.
It contains no commands, parameter values, diagnostics or approval spans.

The extractor identifies which checks support a fix or condition an approval.
Each `required_checks` entry cites an `answer_id` and, for tests, the exact
`target` in that answer. A `result_quote` must appear verbatim in one quotable
span of the answer. For new compatible fixes, it can document a direct
observation without a test or supplement missing, incomplete or grouped
test results. The learning receipt records `verification` as `agent_reported`
if any check relies on a quote or `independent` if all checks pass independently.
Decisions without required checks omit this field.

Independent verification requires an exact match to a captured test.
A qualified reference must match the captured digest. A bare
name must identify a single focused target. The cited invocation must have
one passing test in a focused observation, with no skips. A failure or skip
remains unresolved across review rounds until a later focused pass of the
same test. A pass in another class with the same method name cannot clear it.
A later reviewer’s focused pass can clear an earlier failure while the
executor’s quoted group result remains `agent_reported`.

When a citation omits the file, includes a `..` path component or uses an
absolute path outside the project, a failure or skip with the same test
name can block a quoted result.
When it names only a module or class, any unresolved failure or skip on the
same node can block it because the digest hides the enclosing module and class.

Only observations within one invocation have a reliable order. Concurrent
or later rechecks on the same node can block the claim, including negative
aggregate results whose scope is uncertain.

When the adapter loses observations, the answer records
`check_capture_incomplete`. Its observations cannot verify a check or rule
out a contradiction of an earlier pass. A later execution phase can provide
fresh verification.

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
