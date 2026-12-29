# ADR 0021: Editable Project Memory and Automatic Learning

## Status

Accepted

## Date

2026-11-01

## Context

Multi-agent workflows often repeat the same mistakes across runs or rediscover
project conventions that earlier runs already established. Teams need a way to
carry durable project guidance—called **lessons**—from one run to the next
without locking knowledge inside a vendor-specific memory store.

Adding mutable project memory to Crewplane creates four design tensions:

1. **Deterministic reuse vs. fresh edits.** Crewplane identifies matching runs
   by a **workflow signature** (a hash of compiled inputs and configuration) so
   it can safely skip duplicates and resume interrupted work. If Crewplane read
   mutable lesson files mid-run, two runs with the same signature could receive
   different prompts.
2. **Low-friction adoption vs. unintended provider exposure.** Requiring authors
   to annotate every workflow makes memory easy to forget, while enabling it
   broadly sends task inputs and agent answers to an external model provider.
3. **Relevant selection vs. local-only ranking.** Keyword matching is fast and
   offline, but misses paraphrases and nuanced conditions. Local neural
   reranking requires multi-gigabyte model downloads and adds significant CPU
   latency.
4. **Automatic learning vs. human authorship.** Waiting for manual review of
   every new lesson slows learning, yet letting an agent overwrite hand-edited
   project documentation risks clobbering human intent or acting on rejected
   review proposals.

This decision extends the compiled-plan and artifact-backed resume contracts in
[ADR 0012](0012-preflight-compiled-runtime-execution-plan.md) and
[ADR 0014](0014-artifact-backed-node-boundary-resume.md).

## Decision

Store project lessons as editable Markdown under `.crewplane/memory/`, one
lesson per top-level list item. Freeze recalled lessons into the compiled plan
during preflight, and run learning in a separate isolated workflow after the
parent run finishes.

```mermaid
flowchart LR
    md["Editable Markdown (.crewplane/memory/)"] --> recall["1. Preflight recall (frozen snapshot + batched selector)"]
    recall --> plan["Compiled plan + workflow signature"]
    plan --> parent["2. Parent workflow run"]
    parent --> evidence["Verify published answers"]
    evidence -->|Answer IDs and text| learn["3. Post-run learning (isolated extractor)"]
    md -. "Current lessons for comparison" .-> learn
    learn --> pub["Validate citations, classify the batch and publish eligible changes"]
    pub --> md
    pub --> report["Run summary + learning receipt"]
```

| Durable record | Responsibility |
| --- | --- |
| `.crewplane/memory/*.md` | Single source of truth for current project lessons. |
| Compiled plan and `preflight/memory-selection.json` | Exact frozen text and source locations delivered to each participating role. |
| `manifests/memory/evidence.json` | Local **evidence packet** binding complete answers to their sources and recording task scope and execution context. |
| `.crewplane/memory-state/permissions.json` | Checkout-scoped **local edit permissions** recording which exact lesson revisions Crewplane may update or file automatically. |
| `memory-learning.json` and `logs/summary.md` | Auditable learning report showing saved changes, duplicates, warnings, and conflicts for manual review. |

### Directory-based activation and overrides

The presence of `.crewplane/memory/` (created by `crewplane memory init`) opts
workflows in that checkout into recall and learning by default. Authors can
override participation per workflow or per provider node (`memory: true/false`),
and `settings.memory.enabled: false` acts as a global kill switch that
overrides every workflow and node declaration. Preflight resolves participation
before reading project memory.

### Preflight recall

During preflight, Crewplane captures one consistent **snapshot** (a single
point-in-time read) of the Markdown files, builds a bounded request covering
all participating roles and literal `foreach` items, and runs one internal,
memory-disabled **selector** workflow using the configured memory provider
(defaulting to the first participating executor). When the lesson collection
is large, a local keyword index shortlists candidates before calling the
selector; local `crewplane memory search` uses that same offline keyword index.

The selector returns lesson IDs only; Crewplane validates those IDs and renders
the actual Markdown locally so conditions and exceptions stay intact. Delivered
lessons and recall completion contribute to the parent workflow signature so
duplicate skip and resume remain sound. Verified selector runs can be reused
when inputs match; an ordinary selection failure warns and lets the parent run
without recalled lessons, while cancellation or unconfirmed cleanup stops the
command.

### Post-run learning

After the parent workflow records its terminal result, completes cleanup, and
releases its execution lock, Crewplane starts learning as a separate,
memory-disabled **extractor** workflow. Both successful and failed parent runs
can supply evidence. Because learning runs after parent finalization, an
extraction failure never alters the parent run’s outcome or summary.

Crewplane builds a verified local evidence packet from accepted invocations
that published outputs—including earlier workflow rounds (such as earlier
review or remediation rounds) alongside final selected outputs, while excluding
discarded provider retry attempts. For reviewers, Crewplane binds both the
normalized review used during execution and the original unedited answer so
reviewer qualifications are preserved.

The extractor learns only from complete agent answers, each with a stable ID.
It uses current lessons from a fresh Markdown snapshot for comparison. Frozen
task scope and execution diagnostics stay local. The extractor weighs later
corrections and disagreements, judges scope and decides whether the answers
establish explicit approval and fulfillment of any conditions.

Crewplane validates every citation, including those on discarded proposals.
For a replacement it checks the approval against one contiguous passage in
the cited answer. A reviewer can supply this passage only in a substantive
issue body. A failed quotation check keeps the replacement in the batch so
a matching addition cannot bypass it.

```mermaid
flowchart TD
    parent["Completed workflow"] --> answers["Verify complete agent answers"]
    answers -->|Answer IDs and text| extract["Extract durable lessons"]
    snapshot["Current lessons"] -->|Comparison only| extract
    extract -->|Failure| stop["Show the error and stop"]
    extract --> validate["Validate candidates and answer citations"]
    validate -->|Invalid output| stop
    validate -->|Valid output| quotes["Check replacement approval quotes"]
    quotes --> batch["Classify the whole batch, including blocked replacements"]
    batch --> decision{"Disposition"}
    decision -->|Compatible| add["Prepare addition"]
    decision -->|Approved replacement| update["Prepare same-scope replacement"]
    decision -->|Conflict or invalid quote| blocked["Leave unsaved"]
    decision -->|Equivalent| duplicate["Record duplicate"]
    decision -->|Unsupported| omit["Discard"]
    add --> publish["Recheck and publish under the writer lock"]
    update --> publish
    publish -->|Confirmed saves| file["Consider topic filing"]
    publish -->|No filing| report["Finalize the learning report"]
    file --> report
    blocked --> report
    duplicate --> report
    batch -.->|No eligible changes| retire["Persist observed permission losses"]
    retire --> report
```

### Publication and filing

Crewplane evaluates all proposals from an extraction pass together before
writing:

- **Automatic saves:** Compatible new lessons and verified, explicitly approved
  same-scope replacements save automatically under a writer lock.
- **Duplicates:** Equivalent advice is reported as already present rather than
  duplicated.
- **Manual review:** Unresolved conflicts, ambiguous targets, duplicate copies
  elsewhere in memory, and changes that would break incoming links stay unsaved
  in the run report with both rules, file and line, and the decision needed.

```mermaid
flowchart TD
    subgraph lock["Memory writer lock"]
        direction TB
        losses["Previously observed edits and removals"] --> retire["Retire invalid permissions"]
        state["Current Markdown and permissions"] --> retire
        retire --> current{"Snapshot current?"}
        current -->|No| skip["Skip pending writes"]
        current -->|Yes| verify["Recheck duplicates, links and size limits"]
        verify -->|Replacement| authority["Recheck source, approval, revision and permission ID"]
        authority -->|Invalid| blocked["Leave replacement unsaved"]
        authority -->|Valid| revoke["Revoke affected grants"]
        verify -->|None eligible| skip
        verify -->|Eligible addition| revoke
        revoke --> write["Write and verify Markdown"]
        write --> grant["Issue new grants"]
    end
```

Crewplane replaces a lesson’s guidance or moves a lesson only when it holds a
valid local edit permission in `.crewplane/memory-state/permissions.json` for
that exact checkout and lesson revision. Crewplane grants a permission only
after verifying a write it performed itself, and permanently retires a
permission once an enabled learning pass observes a manual edit, removal, or
ambiguity and successfully persists that removal—even on a pass that saves
nothing (if persisting retirement fails, retirement could not be confirmed:
Crewplane reports a warning and the old permission may remain active until a
later pass confirms retirement or `permissions.json` is deleted).
After a confirmed save, Crewplane may also file permitted lessons into topic
files while enforcing file limits and repairing incoming links across memory
files; repairing an incoming link inside a hand-written (unpermitted) bullet
updates only the link target and never grants permission to replace or move
that bullet. Reopening a historical report with `crewplane memory report` is
strictly read-only and never replays writes or restores permissions.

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

## Rationale

- **Editable Markdown over a database or provider memory.** Plain Markdown lets
  engineers review, diff, version-control, and delete lessons with normal Git
  and editor workflows, without vendor lock-in.
- **Directory-based activation over per-workflow opt-in.** Teams that run
  `crewplane memory init` expect project lessons to apply across workflows
  without editing every `.task.md` file, while `settings.memory.enabled: false`
  and node/workflow `memory: false` provide clear, auditable opt-outs.
- **Provider-guided selection over local-only retrieval.** Local keyword search
  works well for offline lookup (`crewplane memory search`) and shortlisting,
  but misses semantic matches and nuanced rule conditions; local neural
  reranking required multi-gigabyte downloads and exceeded latency budgets in
  evaluation. Running one batched preflight selector workflow per participating
  run balances selection accuracy, zero mandatory model downloads, and
  predictable cost.
- **Automatic publication with checkout-scoped local permissions over
  manual-only review.** Requiring human approval for every compatible addition
  creates review friction that stalls adoption. Limiting automatic guidance
  replacements and topic moves to exact revisions with verified local
  permissions—never reconstructed from run history or matching text (with
  incoming Markdown link target repairs as the narrow exception when filing
  another permitted bullet)—ensures human-authored guidance is never silently
  overwritten, while leaving real conflicts for human judgment.
- **Separate preflight and post-run snapshots.** Freezing recall in preflight
  keeps workflow signatures and resume deterministic; taking a fresh snapshot
  after the run lets learning account for edits made while the workflow ran
  without holding a writer lock during provider calls.
- **Answer-based learning.** Any provider can describe an observed outcome,
  constraint or adopted decision. An agent's command history may be unavailable
  or unrelated to a lesson. Using the same answer contract across providers
  keeps publication independent of command formats and test names.

## Rejected Alternatives

- **Retrieve lessons dynamically at each node invocation.** Mid-run Markdown
  edits would change prompts without invalidating workflow signatures or
  duplicate-skip reuse.
- **Use local neural reranking as the default recall path.** Evaluation showed
  that local CPU reranking missed warm-latency and precision gates while
  requiring ~4.6 GB of model downloads.
- **Require explicit `memory: true` on every workflow.** Easy to overlook when
  adding new workflows to a memory-enabled repository, fragmenting recall and
  learning.
- **Require manual approval for every proposed lesson.** Forces human triage on
  routine compatible additions instead of reserving manual review for conflicts
  and unpermitted edits.
- **Derive edit permissions from run history or matching lesson text.**
  Restoring old run artifacts or pasting earlier text back could silently
  re-authorize edits to human-owned Markdown.
- **Run learning as a final node inside the parent workflow.** Extraction
  failures or timeouts would fail otherwise successful parent workflows and
  entangle learning writes with parent execution locks.

## Consequences

### Positive

- Fresh checkouts can recall shared Markdown lessons immediately without run
  history or mandatory model downloads.
- Workflow runs remain deterministic and auditable: plans record exact frozen
  lessons, and reports separate confirmed saves from manual conflict decisions.
- Hand-edited Markdown is protected from automatic overwrites without blocking
  automatic capture of compatible new guidance.

### Negative

- **Cost and latency:** Batched preflight recall and post-run extraction add
  two internal workflow stages per participating run. In the nominal path each
  stage makes one provider call (and matching verified recall runs can be
  reused), but actual provider calls can be higher because both stages run as
  ordinary workflows subject to configured error retries and quota retries—and
  recall runs one fresh selector workflow if a matched historical recall fails
  verification.
- **Selection and trust limits:** Shortlisting or model judgment can still miss
  relevant lessons. Crewplane verifies where answers came from, but an
  inaccurate claim in an answer can become a lesson. Runtime-generated outputs
  cannot influence frozen recall, and inaccurate or malicious text in Markdown
  can enter future prompts.
- **No multi-file transactions:** Internal memory runs write directly to the
  project root outside managed worktrees (which can dirty tracked memory files
  before workspace runs), and an interrupted topic move can leave duplicate
  copies requiring manual cleanup.

## Related Decisions

- [ADR 0010: Core Positioning - Infrastructure as Code](0010-core-positioning-infrastructure-as-code.md)
- [ADR 0011: Review Execution Workflow Optimization](0011-review-execution-workflow-optimization.md)
- [ADR 0012: Preflight-Compiled Runtime Execution Plan](0012-preflight-compiled-runtime-execution-plan.md)
- [ADR 0014: Artifact-Backed Resume](0014-artifact-backed-node-boundary-resume.md)
- [ADR 0019: Explicit Plugin System](0019-explicit-plugin-system.md)
- [ADR 0020: Bounded Workflow Iteration](0020-bounded-workflow-iteration.md)
