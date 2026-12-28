# Modular Orchestration Architecture

## Context
Crewplane is a DAG orchestration layer for AI tooling. The product goal is stable orchestration semantics with replaceable runtime integrations (CLI today, LLM APIs and web UI later).

The architecture in this repo follows a ports-and-adapters model:
- Core orchestration logic remains fixed.
- Runtime integrations are swapped through explicit contracts.

## Goals
1. Preserve DAG execution behavior.
2. Allow runtime integrations to be replaced without editing orchestration core code.
3. Keep configuration deterministic and explicit.
4. Expose a stable extension surface for open-source contributors.

## Non-Goals
1. Plugin marketplace/discovery in this phase.
2. Dynamic external entry point loading in this phase.
3. Changing workflow schema semantics.
4. Shipping first-party LLM API or web UI implementations in this phase.

## Architecture Overview

### Core (Non-Replaceable)
- `runtime/execution/*`: scheduling, sequential/parallel semantics, failure thresholds, consensus flow.
- `core/workflow/`: workflow parsing, import composition, graph validation, schema checks.

### Replaceable Integrations (Adapters)
- Invoker adapter: how provider calls are executed.
- UI adapter: observer-only live run visualization.
- Artifacts adapter: stage/result/log/manifests/template resolution storage layer.

Current built-in invokers are:
- `cli` for real provider CLI execution
- `mock` for deterministic, cost-free local validation

Current built-in `tmux` UI uses a compact two-pane dashboard with
display-only provider-log presentation when valid adapter metadata exists,
explicit raw log inspect, and observer-only behavior (no invoker override).

### Contracts (Ports)
Stable contracts are under `crewplane.architecture.ports`:
- `ArtifactStorePort`
- `InvokerAdapterPort`
- `UIAdapterPort`
- `UIRuntimePlan`
- `RuntimeComponents`

`crewplane.version.SCHEMA_VERSION` is the source of truth for current config, workflow, and preflight artifact shape validation.

## Configuration Model
The current config schema version is authored in `crewplane.version`. Config uses `settings.integrations`:

```yaml
agents:
  codex:
    cli_cmd: ["codex", "exec"]
    provider_kind: "codex"
    prompt_transport: "stdin"
    prompt_transport_arg: "-"

settings:
  workspace:
    enabled: false
    cache_root: null
    cleanup_on_success: true
    worktree_contract: "blob_exact"
    clean_start: "strict"
    setup_profiles: {}
    setup_timeout_seconds: 600
    identity:
      include_cache_root: false
    max_concurrent_materializations: 1
    disk:
      warn_free_bytes: null
      fail_free_bytes: null
  integrations:
    invoker:
      implementation: "cli"
      options: {}
    ui:
      implementation: "tmux"
      options:
        auto_close_session: true
        quiet_after_seconds: 120.0
        # log_tail_lines: 40 # optional fixed cap; omit or set null to fit the right pane height
    artifacts:
      implementation: "filesystem"
      options:
        log_cli_output: true
  file_access:
    allowed_template_paths: []
```

Workspace behavior:

- `settings.workspace.enabled: false` preserves project-root execution and does not require Git.
- `settings.workspace.enabled: true` is an opt-in feature gate: managed workspaces are allocated only when a workflow declares `worktrees` and provider nodes select them.
- Workflow declarations use `kind: worktree` for lineage-producing mutable checkouts and `kind: snapshot` for writable disposable checkouts.
- Nodes select with `worktree: <name>` or opt out with `worktree: none`; input nodes never allocate provider workspaces.
- Managed workspace preflight validates the `blob_exact` source contract, workflow policy, invoker cwd capability metadata, clean-start policy, and repo-relative workspace-file locators.
- Managed execution enforces bounded materialization and persists auditable
  workspace lifecycle and lineage artifacts. See
  [Workspace isolation architecture](workspace-isolation.md) for its control
  flow, evidence contracts, Git operations, resume behavior, and cleanup model.
- Workspace isolation is source-tree isolation, not a provider sandbox.
- Allowlisted absolute external files remain static preflight resources.

## Implementation Resolution Strategy
Resolution is alias-first with dotted-path override:
1. Alias (`cli`, `mock`, `tmux`, `none`, `filesystem`) resolves through internal registry.
2. Dotted path (`package.module:ClassName` or `package.module.ClassName`) loads directly.

Why this was chosen:
- Explicit and deterministic in production.
- Easy to debug and document.
- No extra runtime dependency.
- Supports internal and external implementations immediately.

## Why We Deferred Entry Points and Pluggy
### Entry-point discovery deferred
- Useful when there is an external plugin ecosystem.
- Adds packaging/discovery lifecycle overhead.
- Deferred until multiple external adapter packages exist and warrant it.

### Pluggy deferred
- Hook systems are valuable for broader extension surfaces.
- Current requirement is adapter replacement at known boundaries, not generic hook dispatch.
- Would add dependency and conceptual overhead with low immediate return.

## Failure Policy
1. Invoker/artifacts adapter load or contract failure: hard fail.
2. UI adapter load/contract failure: hard fail.
3. tmux unavailable when using tmux UI adapter: warn and continue without live dashboard.
4. Live observer startup failure at runtime: warn and continue with base invoker.

## Core vs Replaceable Boundary
### Core responsibilities
- Node dependency ordering.
- Parallel/sequential execution semantics.
- Retry/quota behavior inside invoker implementation.
- Workflow-level success/failure aggregation.
- Review-loop canonical-candidate validation, remediation no-progress handling, artifact-drift detection, and review-state/status persistence.
- Workflow composition (`imports`, namespace rewrite, cycle/collision checks, `{{param:...}}` substitution, declared workflow inputs, import-time input binding, and import prerequisite rewrites).

### Replaceable responsibilities
- Invocation transport (CLI/API/etc).
- Invoker-owned display descriptors for provider log presentation.
- Runtime live visualization and interaction model.
- Artifact storage and template resolution implementation.

## Review-Loop Integrity

Sequential executor/reviewer loops rely on runtime-owned integrity checks rather than adapter-specific permission systems:

- `runtime/execution` chooses the canonical current-round candidate set before reviewers run.
- The runtime skips reviewer calls only for high-confidence invalid candidates or unchanged remediation candidates.
- Artifact drift is detected by snapshotting stage/run artifacts around provider calls.
- Drift inside the current node stage tree is warning-level.
- Shared execution results, manifests, and other reserved run-root log artifacts are treated as fatal only when the invocation was isolated enough that the runtime can attribute those changes safely.
- `logs/summary.md` is always treated as a strict reserved artifact. When an invocation is attributable, `logs/events.ndjson` may only gain event records emitted by that guarded runtime invocation; concurrent node windows fall back to destructive-drift detection to avoid blaming other nodes' legitimate runtime events. Parallel reviewers inside one node share an event capture so their runtime records remain exactly attributable.
- Review-loop nodes persist `review-state/review-loop-status.json`, and `artifacts/results/writer.py` uses that status artifact to finalize results instead of inferring the winner from lexically latest filenames.

This keeps the blackboard contract explicit without adding a second config- or adapter-level permission model.

## Workflow Composition Boundary

Workflow composition is intentionally implemented in `core/workflow/` so adapter contracts remain stable:
- Imports are resolved before runtime execution and before observer/layout rendering.
- Core preflight compiles the composed workflow into a `PreflightExecutionPlan` before runtime execution.
- Runtime execution consumes the compiled plan, an artifact store, runtime services, and same-process secret handles; it does not parse prompt tokens or re-read file-token source paths.
- UI adapters receive observer-only topology data derived from the plan and are not allowed to alter provider invocation.
- Bound imported input nodes are pruned during composition, so runtime and UI layers see only the executable composed DAG plus any unbound file-backed input roots that remain standalone.
- `{{file:...}}`, `{{env:...}}`, `{{var:...}}`, and file-backed `mode: input` sources are compiled by core preflight into ordered prompt fragments, static resources, fingerprints, and runtime locators.
- Imported workflows must match the root workflow `schema_version`; mismatches fail during core parsing/composition.

For bounded iteration, preflight compiles a fixed child procedure and runtime
adds its instances to the existing scheduler when the collection is available.
The artifact layer records and verifies expansions so later operations can
reconstruct the effective plan. Observers receive topology updates; event logs
are not the authority for reconstruction. See
[ADR 0020](adr/0020-bounded-workflow-iteration.md) for the decision and tradeoffs.

## Project Memory Boundary

Project memory spans the existing architectural layers without introducing
hidden cross-node state or vendor-specific runtime paths:

- **Artifacts (`artifacts/memory/`):** Capture consistent Markdown snapshots,
  maintain the disposable local keyword index, build and verify local run
  evidence packets, manage checkout-scoped local edit permissions under a
  writer lock (retiring permissions for any observed edit, removal, or
  ambiguity before writing and granting new permissions only after verified
  readback), perform link-safe topic filing, and persist learning receipts and
  write journals.
- **Core (`core/memory/` and `core/preflight/`):** Resolve participation
  precedence, shortlist large lesson sets, validate selector IDs, render frozen
  role and literal `foreach` selections locally, classify complete extraction
  batches regardless of proposal order, and verify answer citations, verbatim
  approval quotes, and independent focused test checks.
- **Runtime and invokers (`runtime/` and `adapters/invokers/`):** Bind
  published invocation outputs (including earlier workflow rounds and original
  reviewer answers) to node state, and capture provider-specific test check
  observations behind the invoker adapter boundary.
- **CLI (`cli/memory/` and `cli/run/`):** Coordinate the isolated,
  memory-disabled and workspace-disabled recall and extraction workflows from
  the project root, verify reusable selector runs, keep parent outcomes
  unchanged when extraction fails, and expose read-only historical report
  inspection.

See [ADR 0021](adr/0021-project-memory.md) for the architectural decisions,
rejected alternatives, and tradeoffs.

## Extending This Architecture
### LLM API invoker adapter (future)
Implement `InvokerAdapterPort.create_invoker(...)` and return an `AgentInvoker` compatible object.

### Web UI adapter (future)
Implement `UIAdapterPort.create_runtime(...)` and return observer-only runtime UI components.

### Alternative artifact adapter (future)
Implement side-effect-free artifact option canonicalization plus the `ArtifactStorePort` surface via `ArtifactAdapter.create_store(...)` for concrete workflow runs.

Artifact-backed duplicate skip, same-context locking, run-history scan, and
node-boundary resume are filesystem-only in v1. Real execution with another
artifact backend fails before lock/skip/resume/full-run semantics are applied;
`validate` and `run --dry-run` remain side-effect-free advisory paths.

## Compatibility and Migration
- Schema version policy is documented in `DEVELOPMENT.md` and [ADR 0013](adr/0013-version-source-of-truth-and-documentation-drift-reduction.md).
- The current schema version is authored in `crewplane.version`.
- Users should regenerate config via `crewplane init` when templates change.

## Operational Guidance
- Keep new integration implementations constrained to port contracts.
- Avoid leaking adapter-specific concerns into workflow schema.
- Add contract-focused tests for every new adapter implementation.
