# AGENTS.md

Canonical repository instructions for coding agents.

Use this file for repo-wide agent behavior. Use [DEVELOPMENT.md](./DEVELOPMENT.md) for broader engineering context and maintenance notes. More specific `AGENTS.md` files in subdirectories override this file for their subtree.

## Repo Facts

`crewplane` is a Python 3.13+ Typer CLI for running multi-agent workflows defined in Markdown. The core architectural rule is blackboard-style orchestration: providers do not coordinate through shared in-memory state; they communicate through artifacts written under `.crewplane/`.

`project.version` in the root [pyproject.toml](pyproject.toml) is the single source
of truth for the Crewplane release version. `make release-prepare` must refresh
derived metadata, including `uv.lock`, from it.

Crewplane supports Linux, macOS, and WSL. Native Windows acceptance is pending.
Preserve the scope and lifecycle guarantees in
[ADR 0018](docs/architecture/adr/0018-native-windows-support.md), and require its
acceptance evidence before advertising support.

When changing behavior, preserve these properties:

- CLI-first provider integration. The project is built around external AI CLIs, not vendor SDKs.
- Auditable execution. Inputs, intermediate outputs, manifests, and results stay on disk as readable files.
- Explicit boundaries. Config loading, workflow parsing/composition, adapter resolution, provider invocation, runtime execution, artifacts, and observability are separated on purpose.
- Deterministic validation. New behavior should be covered by filesystem-local pytest tests, and mock-driven end-to-end checks should stay available.

## Task References

Consult documentation relevant to the task:

- [Test guidance](tests/AGENTS.md): required when creating, changing, or reviewing
  tests, fixtures, test helpers, or test automation, including under `scripts/`
- [README.md](README.md): product orientation
- [DEVELOPMENT.md](DEVELOPMENT.md): setup, validation, release, and maintenance procedures
- [Module and test map](DEVELOPMENT.md#module-and-test-map): implementation entry points and affected tests
- [Public documentation](docs/index.md): documented user behavior
- [Architecture](docs/architecture/index.md): boundaries, lifecycle contracts, and ADRs

## Coding Standards

- Keep modules cohesive and boundaries explicit.
- Apply established software design principles and patterns within the existing architecture to produce cohesive, loosely coupled, readable, and testable implementations. Use a pattern when it clarifies responsibilities or addresses a concrete source of complexity.
- Design for documented extension needs and expected workloads: keep supported changes local, dependencies and resource ownership explicit, and resource use bounded. Keep abstractions proportional to the task.
- Keep provider-specific invocation transport inside invoker adapters or adapter-owned invoker capability modules. Runtime execution should consume provider-agnostic invoker contracts and should not infer provider behavior from executable names, CLI flags, output formats, quota text, or usage text.
- Do not introduce hidden cross-node state. Downstream behavior should continue to derive from workflow definitions, config, and artifact files.
- Do not weaken template path restrictions casually. `{{file:path}}` is intentionally bounded to the project root unless explicitly allowlisted through `allowed_template_paths`.
- Prefer deleting dead code over leaving compatibility shims, stale branches, or commented-out removals.
- Keep comments rare and high-signal. Explain why a choice exists, not what the code already states.
- Prefer the smallest change that fully satisfies the request and preserves
  existing contracts. Reuse existing mechanisms before introducing new ones.
  Before adding abstractions, dependencies, configuration, tooling, or
  workflows, identify the concrete requirement a simpler solution cannot
  satisfy. Stop expanding scope once the requirements are met.
- Use explicit type hints for public APIs and non-trivial logic.
- Validate inputs at system boundaries: CLI, config, workflow files, template resolution, and adapter interfaces.
- Fail explicitly on invalid state. Do not swallow exceptions or silently continue when correctness is at risk.
- Keep functions focused and readable. Make illegal states hard to represent.
- Do not use same-name import aliases such as
  `from module import Symbol as Symbol`. In facade modules, use grouped imports
  with an explicit `__all__`. In mixed modules where adding `__all__` would
  narrow existing wildcard behavior, import the owning module privately and
  bind the re-exported symbol explicitly.
- New behavior requires deterministic tests. Bug fixes require regression
  coverage. When preventing recurrence, first inspect existing safeguards
  and identify the specific coverage gap. Prefer a focused regression test
  in the existing suite. Introduce additional enforcement mechanisms only
  when existing mechanisms cannot adequately address the gap.
- Avoid hidden fallback behavior unless it is deliberate, documented, and covered by tests.

## Change Guidance

### CLI surface

When CLI changes affect documented behavior or examples, update the affected documentation or templates in the same change.

### Project memory

Crewplane owns retrieval, model and runtime selection, relevance thresholds, and
resource limits. Ship tested defaults in the release. Maintainers own calibration,
quality checks, and performance benchmarks. Enabling memory takes one command,
`crewplane memory init`, with explicit consent for optional numerical downloads. Recall and
learning must work with those defaults without asking users to configure models,
tune thresholds, run benchmarks, or supply release assets.

Editable Markdown is the source of truth.

- **The existing LLM call** judges scope, approvals, rejections and conflicts.
  Replacements require explicit approval for the same scope. Test these
  judgments with extraction cases.
- **Centralize lesson matching and proposal classification.** Reuse the same
  matching rules across extraction, publication, reconciliation and reporting.
  Resolve conflicts across the whole batch, regardless of proposal order.
  A matching addition must never bypass a blocked replacement.
- **Python** verifies evidence IDs and a contiguous verbatim quote for each
  replacement. Under the writer lock, recheck the source, complete snapshot
  and permission ID observed before extraction for that exact revision.
  Independently veto equivalent copies across the corpus, accounting for
  Markdown formatting, aliases and resolved links.
- **Only local current permissions authorize edits and filing.** Never derive
  them from run history, the index or matching text. Persist observed losses
  even on a no-op learning pass. Revoke before changing a revision and grant
  only after verified readback, including source removal for a move. Preserve
  confirmed saves and report permission failures separately. Check both
  byte limits and incoming links at each reachable file revision.
- **Save compatible additions and verified replacements automatically.** Report
  complete proposals and confirmed locations per run. Distinguish verified
  current locations from historical extraction locations. Leave unresolved
  conflicts unsaved and show both rules, file, line and decision needed for
  manual editing.

When extraction fails, display provider errors directly in the interactive
console, skip learning report publication, and leave project memory unchanged.
Never persist provider errors in learning reports.

### Workflow schema, parsing, and composition

Important invariants:

- Workflow schema version must match `src/crewplane/version.py`
- Markdown workflows require one `## <node-id>` section per frontmatter node
- Imports are Markdown-only, alias-namespaced, and must stay within the selected project root
- `{{param:key}}` is composition-time only; unbound params are rewritten to `{{var:key}}`
- `{{node.output}}` references should only be valid for upstream dependencies

### Config and provider invocation

Keep retry, quota, command-building, prompt transport, output parsing, and usage parsing behavior explicit. Provider-specific rules belong behind the invoker adapter boundary or in shared invoker capability modules owned by that boundary. If you add a provider-specific parsing rule or retry condition, add regression coverage for both positive and failure paths.

### Runtime execution

Preserve DAG semantics, manifest dedupe behavior, `--force` override behavior, and the distinction between node concurrency and per-invocation concurrency.

### Adapters and architecture boundaries

For a new integration or adapter change:

1. Update the relevant port contract or adapter implementation.
2. Register the alias in `registry.py` unless a dotted-path-only integration is intentional.
3. Ensure `loader.py` and `bootstrap/container.py` still wire the adapter correctly.
4. Add or update adapter behavior tests and architecture wiring tests.

Port contracts should remain stable extension boundaries. Avoid importing concrete runtime execution or observability implementations into `architecture/ports/`; move shared DTOs or protocol data into architecture-level or core-neutral modules when a port needs them.

### Artifacts, manifests, and templates

The implementation uses hyphenated output directories:

- `.crewplane/execution-stages/`
- `.crewplane/execution-results/`

Keep new docs and code aligned to those paths.

### Observability and tmux UI

The live UI must degrade cleanly:

- `--no-live` should leave execution fully functional
- missing tmux should not break runs
- tmux live mode depends on artifact log capture being enabled

## Validation Expectations

Use the root [pyproject.toml](pyproject.toml) as the single source of truth for
shared test configuration. Keep pytest and coverage settings in their native
tables, and shared validation defaults (profiles, coverage floors, timeouts,
worker settings, and repetition counts) under `[tool.crewplane.validation]`.
Make targets, scripts, and CI must consume that policy rather than repeat
defaults. Add concise comments explaining units, scope, and the reason for
different budgets. Keep explicit per-run overrides and scenario-specific test
inputs separate from shared defaults. Derive related CI job limits from phase
budgets plus setup/cleanup allowances; the policy-loading job alone needs an
independent bootstrap limit before it can read the file.

- Skip tests, dependency installation, and application builds for prose-only
  documentation or agent-instruction work (including review), planning, and
  general codebase exploration or research.
- For code, refactor, test, or fixture changes, run the smallest relevant tests,
  including affected consumers. Classify examples, templates, workflows, and
  configuration by execution impact, regardless of file extension.
- During code review or bug investigation, run targeted tests only when needed
  to reproduce a defect or resolve a concrete behavior question.
- For filesystem, stream, and process changes, inspect the affected POSIX and
  Windows implementations. Report native-platform validation separately from
  static checks, and identify unverified platforms.
- Do not run broad validation by default, including `make check` or unscoped
  `make test`. Broaden only for an explicit request for that scope, a procedure
  requiring that local gate, or a concrete impact that narrower checks cannot
  adequately verify; explain why. Preserve required CI and release checks.
- Reuse successful results while relevant inputs and environment are unchanged.
  Rerun affected checks after relevant changes, not solely for review or handoff.

Use the [focused-test commands](DEVELOPMENT.md#testing-expectations). Review the
final diff and report check results, intentional skips, and material gaps.

## Documentation Expectations

For documentation accompanying code changes, update only material made inaccurate
or materially incomplete by the change. Choose the document by its audience and
purpose:

- [CHANGELOG.md](CHANGELOG.md): Record only notable user-facing changes. Keep
  entries concise and outcome-focused, without implementation details or commit
  inventories. Omit internal tooling, CI, tests, refactors, and developer workflow
  changes unless they affect user-facing behavior.
- [DEVELOPMENT.md](DEVELOPMENT.md): Keep developer and maintainer procedures current
  when setup, validation, release, or maintenance workflows change. Describe
  prerequisites, actions, and expected results. Omit implementation details and
  change inventories.
- [ADRs](docs/architecture/adr/): Record only important, durable architectural
  decisions, including their context, rationale, alternatives, and consequences.
  Omit implementation details and test inventories. Routine bug fixes and
  refactors do not warrant an ADR or additions to an existing one.

Update architecture documentation when the described boundaries, responsibilities,
durable contracts, or lifecycle guarantees change. Fixing an implementation to
uphold an existing guarantee does not itself require an architecture update.

Keep each explanation in its canonical location. Avoid duplicating explanations
across documentation.

Check for affected documentation when changing:

- CLI flags or defaults
- config keys or schema versions
- workflow composition/import behavior
- artifact directory layout
- built-in integration names or options
- generated example templates

## Guidance Maintenance

- Keep instructions specific, consistent, and compact. Remove or rewrite outdated guidance instead of layering conflicting rules.
- Keep shared repository rules here. If guidance only applies to a narrower area, place it closer to that scope instead of expanding this file indefinitely.
- If instructions grow large, split them by scope so the most relevant guidance stays nearest to the work it controls.

See [Maintaining Agent Guidance](DEVELOPMENT.md#maintaining-agent-guidance) for how to verify instruction changes.
