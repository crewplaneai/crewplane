# ADR 0021: Editable Project Memory and Automatic Learning

## Status

Accepted

## Date

2026-11-01

## Context

Project lessons can change between workflow compilation and provider invocation.
Crewplane uses the compiled workflow signature to decide whether to reuse an
earlier run. Looking up a lesson at invocation time would allow two runs with
the same signature to receive different versions of that lesson.

Run artifacts can supply evidence for new lessons. Even a successful workflow
can contain partial failures or unresolved review findings. A lesson drawn
from its output must retain those qualifications. An edit to project memory
during extraction may invalidate a proposal before it can be saved.

## Decision

Use eligible Markdown files under `.crewplane/memory/` as the authoritative
source of project lessons. The directory's presence enables memory by default
for the checkout. Workflow and provider-node settings can override that
default. A separate setting controls post-run learning.

### Preflight recall

During preflight, the artifact layer captures one snapshot of the eligible
files. For each participating provider role, lexical retrieval matches terms
and identifiers from the node ID, task text, and static inputs against sections
in that snapshot. The search index is a cache derived from Markdown. If the
index is missing or stale, Crewplane can rebuild it or search the captured
sections in memory.

The execution plan stores the selected lessons as literal prompt text. The
lesson identities and rendered text contribute to the workflow signature.
Generated `foreach` instances inherit their template's selection. Before
execution or reuse, Crewplane verifies the saved selection receipts against
the plan.

### Post-run learning

The CLI starts learning only after it records and displays the parent result,
confirms cleanup, and verifies release of the execution lock. It records
those facts in `manifests/completion.json` for successful and failed
memory-enabled runs, including recall-only runs.

The CLI takes a fresh snapshot of the Markdown as the baseline for extraction.
It compiles a separate, packaged extraction workflow with recall and learning
disabled. Extraction uses Crewplane's standard invocation, retry, quota,
artifact, and cleanup mechanisms. Crewplane assigns identifiers to bounded
excerpts from verified run artifacts and preserves the qualifications on
provider claims.

The artifact layer automatically saves compatible proposals. Before writing,
it takes the memory writer lock and checks the current files against the
extraction baseline. A mismatch stops automatic saving. The run report
records each proposal, its evidence, confirmed save locations, and any manual
action required. The CLI reports ordinary learning failures separately from
the recorded parent outcome. Unconfirmed cleanup fails the command.

## Rationale

When the Markdown files are versioned, a repository diff captures both direct
edits and automatically saved lessons. The execution plan preserves the text
selected for each role even after the source files change.

Checking proposed writes against the preflight snapshot would treat edits made
during the parent run as conflicts, even if extraction could incorporate them.
The post-run baseline includes those edits. Checking it at publication limits
the writer lock to file operations.

## Rejected Alternatives

- A JSON store with immutable revisions would preserve lesson history at the
  cost of dedicated tooling to create a valid revision for each edit.
- Mandatory review could catch unsupported claims before they enter recall,
  at the cost of delaying every compatible addition until approval.
- Unconditional writes could overwrite intervening edits or save conflicting
  advice without flagging it for review.
- Retrieving lessons at runtime or for each generated item would make execution
  and reuse depend on changing project files.
- A final node in the parent workflow would couple learning failures to its
  outcome. A background observer would give a second component ownership of
  completion.
- Provider-native memory would give each invoker a different source of project
  knowledge and leave Crewplane unable to verify the context used for reuse.

## Consequences

- Edits and deletions affect future plans. Earlier plans, logs, and backups can
  retain the text they used.
- Lexical retrieval avoids model inference during preflight. It can miss a
  relevant lesson when the task and the lesson use different terms. Inputs
  produced during execution cannot influence the frozen selection.
- Extraction can send task and output excerpts, memory paths and headings, and
  selected lessons to a provider. Evidence references trace a claim to its
  source. Automatic saving can carry an incorrect claim or a malicious
  instruction into later prompts.
- The writer lock coordinates Crewplane processes. An external edit between
  the final check and file replacement can escape conflict detection. Later
  edits can move or remove a lesson from its recorded location.

## Related Decisions

- [ADR 0010: Core Positioning](0010-core-positioning-infrastructure-as-code.md)
- [ADR 0011: Review Execution Workflow Optimization](0011-review-execution-workflow-optimization.md)
- [ADR 0012: Preflight Compiled Runtime Execution Plan](0012-preflight-compiled-runtime-execution-plan.md)
- [ADR 0014: Artifact-Backed Node-Boundary Resume](0014-artifact-backed-node-boundary-resume.md)
- [ADR 0019: Explicit Plugin System](0019-explicit-plugin-system.md)
- [ADR 0020: Bounded Workflow Iteration](0020-bounded-workflow-iteration.md)
