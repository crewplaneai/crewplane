# Project memory

Project memory recalls lessons from your checkout and can learn from runs. It is
separate from provider-native memory. Run `crewplane memory init` in the project
root to create `.crewplane/memory/MEMORY.md` without overwriting existing notes.
Keyword search works immediately and needs no downloads.

The directory enables memory by default for the checkout, and learning is on by
default. After an eligible run, learning sends retained task and output evidence,
a catalog of memory paths and headings, and selected existing lesson text to a
provider. It can automatically save compatible lessons. Before running a workflow,
set `settings.memory.learn: false` in `.crewplane/config.yml` for recall only:

```yaml
settings:
  memory:
    learn: false
```

Set `memory: false` on a workflow to change its inherited default, or on a
provider node to opt that node out. An explicit `memory: true` on a node or an
imported workflow can override the workflow default; see the
[precedence rules](../reference/workflow-syntax.md#memory). Another participating
node may receive and repeat an opted-out node’s output.

Recalled and learned lessons can be wrong; verify them before use. Memory is not
a security boundary or a defense against malicious instructions in recalled text.
A provider may also have its own memory and filesystem access.

Give each lesson a heading and write its fact or procedure in the body. Include
the conditions that make it applicable. A bare topic heading has no lesson text
to recall. You can add topic files using the
[supported paths](../reference/artifacts.md#project-memory).

```markdown
## Payment timeouts

Retry a timed-out charge only when the request has an idempotency key.
A charge may have completed before the client timed out.
```

## Recall and edit lessons

```sh
crewplane memory search "payment timeout retry"
crewplane memory doctor
```

Each new execution plan captures current Markdown once. Recall uses each role’s
task text and checks for exact matches to its node ID. Reviewers also inherit
the executor’s task and its eligible static inputs, including referenced files.

Recall carries introductory text before the first heading into the sections it
governs. A `Prerequisite` or `Prerequisites` heading applies to the procedures
under the same parent heading. You can also name the parent, as in
`Prerequisites for billing maintenance` under `Billing maintenance`.
Use a sibling `Scope`, `Limitation`, or `Limitations` heading for conditions
shared by procedures under the same parent. These headings can end with a colon,
as in `Prerequisites:`. Keep each rule and its exceptions under a single heading.
For a procedure with numbered steps, use a parent heading such as
`## Replica upgrade procedure` with child headings such as `### 1. Drain traffic`
and `### 2. Apply the upgrade`. Recall keeps the steps together.

For independent procedures, put their shared scope in its own paragraph, for
example “These procedures apply only to the billing database.” You can declare
independence with “Each entry below is an independent operating procedure.” or
“The tasks below are independent.” Put the declaration in its own paragraph.
Each selected procedure carries the full introduction. When a procedure and its
qualifications exceed the recall budget, Crewplane skips it.

The plan retains the source paths and exact text it delivers. Relative links in
search results and recalled sections resolve from `.crewplane/memory/`. Edits
and deletions take effect with the next plan. An active run and its `foreach`
instances keep their frozen selections. Current workflow instructions govern
the task.

`validate` and `run --dry-run` read current Markdown without changing the project.
An actual run or search can refresh `.crewplane/cache/memory-index.sqlite3`.
Crewplane creates this file with owner-only permissions because it contains lesson text.
You may delete this cache. If Markdown is unreadable or unstable, exceeds the
16 MiB source or 32 MiB preparation budget, or exceeds the per-file parser
limits, the plan records a diagnostic and the run continues without recalled
context.

Crewplane matches words and identifiers for workflow recall and `memory search`.
`crewplane memory doctor` shows search readiness and the installation status
of any assets prepared for maintainer evaluation.

## Learning after a run

After recording the parent result, completing cleanup and releasing the
execution lock, Crewplane sends bounded retained evidence to the first
participating executor. An explicitly configured `settings.memory.extractor`
selects another agent. Agent reports, partial failures and unverified claims
retain their qualifications. A failed workflow can still supply evidence.

Crewplane reports up to five complete proposals and automatically appends
compatible new lessons to Markdown. Different topics can use the same lesson
heading, such as `Expiration` for login sessions and cached thumbnails. When a
title matches and the topic is unclear, the proposal stays in the run report
for manual review. Lessons remain eligible for future recall while present in
canonical Markdown. Crewplane can group related sections into
topic files. If a concurrent edit removes a lesson after its append was
confirmed, the report retains the append confirmation and marks the current
location unconfirmed. Edit or delete Markdown to correct the project’s knowledge.

The terminal and `.crewplane/execution-stages/<artifact-key>/logs/summary.md`
show the complete lessons, their evidence, actual save locations and any manual
work. An artifact adapter can choose a different summary path inside the same
run. The structured receipt is
`.crewplane/execution-results/<artifact-key>/memory-learning.json`. Long evidence
quotes are marked `Excerpt shortened.` in the lesson. The receipt keeps the full
retained excerpt for each citation. Relative links in a saved excerpt resolve to
the same targets as in the original report, including references defined later
in that report. If the report or its reference definitions exceed processing
limits, the receipt directs you to the original for reference links. For an
unsaved lesson, inspect the destination and check its qualifications. If it
conflicts with an existing lesson, reconcile the claims before editing. Add the
appropriate text and retain its generated HTML comment delimiters so recall
delivers the lesson, qualifications and evidence together. For an unconfirmed
save or changed evidence, inspect the destination before retrying. Historical
reports are excluded from recall.

Reopen the original report using the `Artifact key` printed by `crewplane run`.

```sh
crewplane memory report --run <artifact-key>
```

The command displays proposals from the original attempt. You can still read a
finalized report after moving the project. Lesson locations reflect what the run
confirmed at the time. Manual copy and inspection instructions use the current
checkout. Recovery of an interrupted report requires the original location.

## Participation and version control

Removing the canonical directory disables the source. Recreate it or run
`crewplane memory init` to enable it again. Deleting a lesson does not erase it
from earlier plans, logs, backups, or active runs; these records can contain
sensitive data.

Track the canonical Markdown you want to share. Keep the index, its sidecars,
lock and temporary files, and execution artifacts ignored. If the repository
ignores the whole `.crewplane/` directory, explicitly add the intended Markdown
files or adjust the parent ignore rules. Workspace-enabled runs require a clean
tracked checkout. See the [workspace guide](workspace-isolation.md).
