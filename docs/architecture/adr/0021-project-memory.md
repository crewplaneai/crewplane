# ADR 0021: Editable Project Memory and Automatic Learning

## Status

Accepted

## Date

2026-11-01

## Context

Project lessons can change during a workflow. Reading them at invocation
could give runs with the same signature different instructions. Using the
preflight copy for learning would overlook edits made during the run.

Run evidence can include both approved and rejected proposals. Even explicit
approval to change a rule cannot establish which copy Crewplane may edit.

## Decision

Keep project lessons in editable Markdown. Freeze recall in the compiled plan
and run learning separately after the parent workflow finishes.

| Record | Purpose |
| --- | --- |
| Markdown under `.crewplane/memory/` | Source of truth for current lessons, one per top-level list item. |
| Plan and selection receipts | Exact text and source locations selected for each provider role. |
| `.crewplane/memory-state/permissions.json` | Bounded local record of the revisions Crewplane may edit or move. |
| Run evidence, learning receipt and write journal | Proposal sources, attempted writes and confirmed saves. |

### Preflight recall

The memory directory opts workflows into recall and learning by default.
Workflows and provider nodes can override participation.
`settings.memory.enabled: false` takes precedence over all declarations.
Preflight resolves participation before reading project memory.

Artifacts capture a single Markdown generation. Core prepares static role
inputs and a bounded collection of complete lessons. A local lexical index
can narrow large collections and support offline search. The CLI runs one
packaged, memory-disabled selector before parent identity is final. Only IDs
offered to each target are accepted. Core renders the corresponding Markdown
locally, preserving conditions and exceptions.

The ordinary workflow signature identifies reusable selector runs. The CLI
verifies their retained inputs, output and completion proof and permits one
fresh run if verification fails. Read-only previews can leave recall pending.
Cancellation or unconfirmed cleanup stops execution. Ordinary selection failure
leaves the parent with empty selections and an incomplete recall flag.

Role and item ownership, delivered lesson identities, literal text, limits
and completion contribute to the parent signature. Unselected candidates and
child run keys do not. Artifacts verify selection receipts before execution
or reuse. Literal `foreach` items have individual frozen selections. Generated
items inherit template selections without consulting current Markdown.

### Post-run learning

The CLI starts learning after it records and displays the parent result,
confirms cleanup and verifies execution lock release. It records completion
in `manifests/completion.json` for participating runs.

```mermaid
flowchart TD
    snapshot["Fresh Markdown snapshot"] --> extract["One extraction pass"]
    evidence["Verified run evidence"] --> extract
    extract -->|Failure| stop["Show the error and stop"]
    extract -->|Success| batch["Classify the whole batch"]
    batch --> prepare["Prepare file revisions"]
    prepare --> publish["Publish eligible changes"]
    publish -->|Confirmed saves| file["Consider topic filing"]
    publish -->|No filing| report["Finalize the learning report"]
    file --> report
    batch -.->|Duplicates and conflicts| report
```

Successful and failed runs can supply evidence. The packaged extraction
workflow uses standard invocation, retry and quota policies with recall and
learning disabled. It considers demonstrated fixes and adopted decisions
within the frozen task scope. The model evaluates causality, contradictions,
adoption and approval conditions for each claim. An assertion alone cannot
establish a fix. A successful pass may yield no proposals.

Runtime binds individual agent outputs to their published bytes, including
earlier attempts and selected final work. The normalized review establishes
execution provenance and the bound original preserves qualifications.
Artifacts reverify all eligible sources and retain one ordered evidence packet.
Incomplete eligible answers prevent extraction. The child receives complete
answers with IDs and current comparison lessons from a fresh snapshot.
Recalled lessons inform comparison and supply no new authority.

Invoker adapters own observation capture. Runtime associates observations
with accepted attempts. Core validates answer citations, contiguous approval
quotes and quoted outcomes. The extractor judges whether a quoted outcome
supports a new compatible fix. Replacements based on fixes and approvals
conditioned on tests require independent focused passes. Host-only checks
and lifecycle information remain outside the extraction prompt. Execution
warnings accompany affected proposals in run reports and stay out of newly
saved guidance.

Core evaluates the whole batch regardless of proposal order.

- Save compatible additions and verified replacements automatically.
- Report equivalent advice as already present.
- Leave disputed rules unchanged. A blocked replacement also blocks a
  matching addition. For an unresolved conflict, report both rules, the file
  and line, and the decision needed for a manual edit.

Failed extraction leaves memory and the parent summary unchanged. The CLI
retains the attempt records and publishes no learning receipt. Unconfirmed
cleanup fails the command.

### Publication and filing

The CLI saves a preliminary receipt and summary before publication. The
writer and topic organizer acquire the same lock in separate phases. Each
rechecks its own snapshot against all eligible files.

```mermaid
flowchart TD
    subgraph lock["Memory writer lock"]
        direction TB
        losses["Previously observed edits and removals"] --> retire["Retire invalid permissions"]
        state["Current Markdown and permissions"] --> retire
        retire --> current{"Snapshot current?"}
        current -->|No| skip["Skip pending writes"]
        current -->|Yes| verify["Recheck each change"]
        verify -->|None eligible| skip
        verify -->|Eligible| revoke["Revoke affected grants"]
        revoke --> write["Write and verify Markdown"]
        write --> grant["Issue new grants"]
    end
```

Crewplane issues a grant only after reading back and verifying the written
bytes. Each grant covers one exact bullet, its path, enclosing guidance and
reference definitions.
If extraction, preparation or filing observes a changed, missing or ambiguous
revision, the writer retires that grant even if the text returns before
locking. This check runs even if the snapshot is stale or the batch is empty.
Using the grant ID preserves any newer permission for identical text.

Replacement requires explicit approval for the same scope. Under lock, the
writer verifies the original target and grant ID, the evidence ID, a
contiguous verbatim quote and the source digest. An equivalent copy anywhere
in memory blocks replacement. Recall and publication share matching rules
for Markdown formatting and resolved links.

After a confirmed save, the organizer can copy a lesson to a topic file.
It repairs links and confirms source removal before granting permission at
the destination. Each intermediate revision must preserve incoming links
and fit the byte limits for source Markdown and expanded lessons.

### Interrupted writes

Before unlocking, both phases use a final snapshot to reconcile permissions
and verify current locations. A confirmed save stands even if its location
can no longer be verified.

```mermaid
flowchart TD
    save["Interrupted save"] --> inspect["Check files and permissions"]
    move["Interrupted move"] --> inspect
    inspect --> complete{"State verified?"}
    complete -->|Yes| retire["Retire invalid permissions"]
    retire --> locate["Verify current locations"]
    complete -->|No| partial["Flag unverified results"]
    locate --> report["Report saves and permission issues separately"]
    partial --> report
```

Current Markdown can confirm a change another writer applied. Reports
distinguish verified locations from those recorded at extraction and flag
failed permission retirement even on empty passes. Reopening a report
never replays writes or restores permissions.

## Rationale

Separate snapshots preserve execution identity and let extraction account
for intervening edits. The writer lock serializes file changes while leaving
provider calls outside the lock.

A maintainer can restore an earlier bullet word for word. A replacement
requires the same grant observed before extraction. Matching text, run
history and the index cannot restore a retired grant.

A new commit invalidates a prepared write. An unchanged revision retains its
grant across commits on the same named branch in the same worktree. With
detached HEAD, both checks require the same commit.

## Rejected Alternatives

- **Retrieve lessons at invocation time.** Edits could change prompts without
  invalidating reuse.
- **Store lessons in a revision database or provider-native memory.** Direct
  edits would require special tooling or depend on the provider.
- **Reconstruct permissions from history.** Restoring old run records could
  reinstate a permission invalidated by a manual edit.
- **Require review of every proposal.** Independent additions would also
  have to wait for approval.
- **Make learning a final parent node.** Extraction failure could change the
  parent outcome.

## Consequences

### Positive

- A fresh checkout can recall lessons without run history. Versioning the
  Markdown makes direct edits and automatic saves reviewable.
- Maintainers can audit what each role received and resolve disputed rules
  without delaying independent saves.

### Negative

- Shortlisting and model selection can miss relevant advice. Runtime inputs
  cannot influence the frozen selection.
- Recall can send tasks, inputs and lessons to a provider.
  Learning can also send complete answers. Incorrect
  advice or malicious instructions can enter future prompts. Earlier plans
  and logs can retain deleted text.
- External edits can escape the final write check. Changes reversed between
  observations are invisible. If retirement fails, restoring old text can
  reactivate a permission.
- There is no multi-file rollback. An interrupted move can leave two copies.
  Failed revocation stops the affected write. Failed grants leave confirmed
  saves intact.

## Related Decisions

- [ADR 0010: Core Positioning - Infrastructure as Code](0010-core-positioning-infrastructure-as-code.md)
- [ADR 0011: Review Execution Workflow Optimization](0011-review-execution-workflow-optimization.md)
- [ADR 0012: Preflight-Compiled Runtime Execution Plan](0012-preflight-compiled-runtime-execution-plan.md)
- [ADR 0014: Artifact-Backed Resume](0014-artifact-backed-node-boundary-resume.md)
- [ADR 0019: Explicit Plugin System](0019-explicit-plugin-system.md)
- [ADR 0020: Bounded Workflow Iteration](0020-bounded-workflow-iteration.md)
