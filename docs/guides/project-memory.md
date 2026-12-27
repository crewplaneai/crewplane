# Project memory

Project memory recalls lessons from your checkout and can learn from runs. It is
separate from provider-native memory. Run `crewplane memory init` in the project
root to create `.crewplane/memory/MEMORY.md` without overwriting existing notes.
Keyword search works immediately and needs no downloads.

The directory enables recall and learning by default for this checkout.
**Recall can send task inputs and candidate lessons to a provider before the
workflow runs.** After a run, learning can send complete agent answers and
current lessons to that provider and automatically save compatible guidance.

To turn both off for every workflow, set `settings.memory.enabled` to `false`
in `.crewplane/config.yml`.

```yaml
settings:
  memory:
    enabled: false
```

This setting overrides even an explicit `memory: true`. Runs skip memory
reads, provider calls for memory, and learning reports. Existing lessons,
permissions and history stay in place. Set `enabled` back to `true` to resume.

With memory enabled, set `memory: false` on a workflow to change its inherited
default, or on a provider node to opt that node out. An explicit `memory: true`
on a node or an imported workflow can override the workflow default. See the
[precedence rules](../reference/workflow-syntax.md#memory). Another participating
node may receive and repeat an opted-out node’s output.

Recalled and learned lessons can be wrong; verify them before use. Memory is not
a security boundary or a defense against malicious instructions in recalled text.
A provider may also have its own memory and filesystem access.

Write one top-level Markdown bullet per lesson. Put its conditions and
exceptions on indented continuation lines so they stay with the advice. Prose
outside bullets, including text under headings, is not recalled. The main
`MEMORY.md` file may start with an optional `# Project memory` title; other
top-level content can prevent automatic additions. If saving is refused, put
the guidance and its conditions inside bullets, then use the run report to
recover the proposal. Use the same bullet format for
[supported topic files](../reference/artifacts.md#project-memory).

```markdown
# Project memory

- Retry a timed-out charge only when the request has an idempotency key.
  A charge may have completed before the client timed out.
- Use `save_unconfirmed` when a write may have started and readback
  cannot establish the outcome.
```

## Recall and edit lessons

```sh
crewplane memory search "payment timeout retry"
crewplane memory doctor
```

Search runs locally and matches words and identifiers. For workflow recall,
Crewplane captures Markdown once and prepares a task for each participating
role. It includes the workflow description, node ID, task text, eligible
variables and up to 32,000 characters from each static file or file input.
Reviewers inherit relevant executor context. Each literal `foreach` task
includes its complete item after sensitive fields are removed. Item paths
do not trigger file reads. Runtime-generated collections share template
selections.

Crewplane excludes environment values, sensitive variable and item field names
and their values, and runtime output. Review the text of your tasks, static
inputs and memory files for sensitive material before enabling memory.

One packaged recall workflow asks the memory provider to choose lesson IDs
for all tasks. Crewplane sends shared instructions once. It includes all
eligible lessons when the collection fits within 32,000 serialized characters,
even if the task has no searchable keywords. For larger collections, it
shortlists complete lessons by keywords and identifiers across tasks.
If the task data, lessons and packaged instructions together exceed 128,000
characters, Crewplane skips the provider, warns and continues without recall.
The provider may select nothing.

Crewplane renders the selected Markdown locally in preference order, counting
equivalent lessons once. Each role gets
up to five bullets within 8,000 rendered characters by default. If a bullet
cannot fit with its conditions and exceptions, Crewplane tries the next one.

Before checking whether to skip or resume the parent, Crewplane can reuse a
verified successful recall run with the same inputs, even with `--force`. It
retries an invalid historical result once with a fresh run. If selection fails,
Crewplane warns and continues without recalled lessons. Learning can still
run. A busy selector lock, cancellation or unconfirmed cleanup or lock
release stops the command.

The plan retains the source paths and exact text it delivers. Relative links in
search results and recalled bullets resolve from `.crewplane/memory/`. Edits
and deletions take effect with the next plan. An active run and its `foreach`
instances keep their frozen selections. Current workflow instructions govern
the task.

For participating workflows, `validate` and `run --dry-run` read current
Markdown without changing the project.
An actual run or search can refresh `.crewplane/cache/memory-index.sqlite3`.
Crewplane creates this file with owner-only permissions because it contains lesson text.
You may delete this cache. If Markdown is unreadable or unstable, exceeds the
16 MiB source or 32 MiB preparation budget, or exceeds the per-file parser
limits, the plan records a diagnostic and the run continues without recalled
context.

`crewplane memory doctor` shows search readiness and the installation status
of any assets prepared for maintainer evaluation.

## Learning after a run

After recording the parent result, completing cleanup and releasing the
execution lock, Crewplane verifies the retained sources. The extraction
workflow receives only answer IDs, complete answers and relevant current
lessons. Small collections enter comparison in full. For larger collections,
Crewplane includes unchanged recalled revisions and uses answer text to find
additional lessons. Age, repetition and renaming alone do not justify editing
a rule. Checks, task prompts and logs stay local unless an agent included
their contents in an answer.

Both memory workflows default to the first participating executor. Set
`settings.memory.extractor` to select another agent for both. With the
built-in CLI invoker, Codex and Claude memory workflows
default to `high` reasoning independently of the parent workflow. Commands that
already set reasoning or cannot accept the extra argument use their native settings.
Successful and failed workflows can both supply evidence. Crewplane considers
two kinds of lessons.

- **Demonstrated fixes** explain what failed, why it failed and how to prevent
  it. A new compatible lesson can cite a specific observed correction without
  an automated test. Run reports flag lessons that rely on an agent's account.
  A quoted result cannot override an unresolved failure or skip. Replacements
  based on fixes still require independently verified focused passes.
- **Adopted decisions** explain what the project decided, where the rule applies
  and which conditions or exceptions matter. A passing test alone cannot
  establish a policy. Tests are required only when approval depends on them.

Crewplane includes earlier reviews and corrections alongside final work,
including qualifications in the reviewer’s original answer. If an eligible
answer is missing, changed or too large to verify, or the provider cannot
accept the complete prompt, learning fails without changing the parent
result, summary or memory. The built-in Codex integration can capture test
names and result counts from completed pytest commands, including the focused
Crewplane test launcher.
Those counts describe the selected tests as a group. They record what Codex
observed and cannot prove that the entire change is correct. Other providers
can still supply agent reports and evidence of adopted decisions.

The extractor evaluates each claim separately. An unresolved review can
disprove one fix while leaving another well supported. Missing evidence,
unclear scope or a run that only repeats settings can lead to zero proposals.
The extractor compares the scope of up to five proposals with the current
Markdown. Crewplane verifies citations and replacement quotes, appends
compatible guidance, reports equivalent advice as already present and
saves repeated advice at most once.

When a contributing invocation failed, the terminal, parent summary and
`crewplane memory report --run <run-key>` show a verification warning beside
the affected guidance. The warning stays out of new bullets. The learning
receipt retains compact evidence references, limitations and omissions. Existing
Markdown stays as authored.

Crewplane can update a bullet automatically when the extractor finds an
explicit project decision that supersedes it for the same scope. For example,
“Staging deployments now require two backups instead of one” can update an
existing staging rule. The extractor reads the decision in context, including
any conditions and later review outcomes. No particular phrasing is required.

The writer verifies that the extractor received the complete bullet, quoted
one contiguous decision passage from a cited agent output and targeted a unique current
revision with local permission. A named test condition also requires a verified
passing observation. The writer rechecks the source under the writer lock.
A successful learning pass removes permission for a changed, missing or
ambiguous revision even when the pass saves nothing. Pasting the old text
back or rebuilding the index cannot restore that permission.
If a manual copy or an interrupted move leaves two live
copies, Crewplane leaves the replacement for review. The copy check accounts
for Markdown formatting and resolved link destinations across all memory files.
If another writer moves the original rule while extraction runs, adding the
proposed rule elsewhere still leaves the change for review.

When the extractor cannot resolve a conflict, the run report shows the current
guidance with its file and line, the proposed rule, why they disagree and the
decision needed. The report follows line shifts and links rewritten during
filing. If the rule can no longer be verified, the report labels the earlier
text and location as unconfirmed. Resolve the conflict by editing the Markdown
directly. A conflict blocks replacement of the disputed bullet. It also blocks
any addition or replacement that repeats the disputed advice in that extraction.
Independent proposals can still be saved.

If the target is ambiguous or the replacement would duplicate another bullet,
Crewplane leaves the complete proposal in the run report. The check includes
bullets in the extraction snapshot even if another proposal would change them.
If several replacements would turn different bullets into the same rule,
Crewplane leaves all of them for review.
Crewplane also leaves a replacement for review if it would remove or redirect
a Markdown link from elsewhere in project memory to a heading in the file.
When a new link depends on a heading proposed for another memory file,
Crewplane confirms the heading was saved before publishing the link.

### Local permissions and filing

On first use or in a fresh checkout, Crewplane can recall all eligible
Markdown. Existing bullets remain yours to edit. A confirmed new save creates
local permission to update or file that exact bullet. Changing an enclosing
heading or the introductory prose in its section invalidates the permission,
even though recall still uses the standalone bullet. A duplicate proposal
cannot grant permission for a manual bullet. Deleting run artifacts has no
effect on permissions.

Deleting `.crewplane/memory-state/permissions.json` protects all existing
bullets from automatic edits and filing. Future additions can still earn
permission. If this file is unreadable or unsafe, Crewplane defers writes.
Inspect the path, correct access problems or remove the damaged state to
start with no permissions. Restoring an old permission file is unsupported.
Review any unsaved proposal against the current Markdown and edit it directly
if you accept it.

After a confirmed save, Crewplane can file root bullets with a verified topic in
one unambiguous existing topic file at any root size. A non-root source must
contain more than 28,000 characters before any of its bullets can move, even
to an existing topic file. Creating a new topic file also requires at least four
bullets sharing the verified topic. At the root, a new-file split requires at
least 20 bullets or more than 12,000 characters. The local permission retains
the topic across runs. A move preserves lesson text and relative link targets.

Permissions apply to one memory directory and one checkout at a time. In Git
they follow a named branch in the same worktree across commits. Detached HEAD
requires the same commit. Outside Git they apply to the project path. Switching
branches leaves permissions inactive until you return. The first new grant on
another branch replaces the old set, so switching back then requires fresh
saves.

If source contents change after extraction, Crewplane stops saving against that
snapshot. It can confirm that another writer already applied the same advice.
For a replacement, a matching bullet that was already in the file does not
by itself prove the target was updated.
Other outstanding proposals stay in the run report for manual review. If only
a replacement's evidence disappears, an independently prepared write to another
file can still proceed against the original snapshot. Each file write must
keep both the Markdown source and expanded lessons within the recall limits,
even if publication stops before the next file.

### Completion report and recovery

A permission warning is separate from the save counts. If Crewplane could
not retire old permissions, restoring the earlier Markdown can make those
permissions active again. Keep the edit in place until a learning pass
succeeds without a permission warning in the same checkout.

A confirmed save survives a later failure to record its permission. An
interrupted move can leave two copies without permission to edit either one.
Inspect the reported files, keep the intended guidance and correct links
manually. Removing one copy does not grant permission to the other.

Normal completion prints one **Project memory** section with added, updated,
already-present, unsaved and write-unconfirmed counts. A duplicate of an unsaved
lesson appears as a repeated proposal. The console and run summary show the
saved bullets grouped by destination. For advice already in memory, they show
the proposed wording and the verified file. Links resolve from each report's
location.
For example:

```text
3 proposals. 1 added, 1 updated, 1 already present.
```

If extraction fails, the console shows the failure and the exit code when
available. An interactive terminal also shows the provider's diagnostic.
Redirecting or piping the output omits that diagnostic. Provider output can
contain sensitive information. [Review it before sharing](reproducible-support-bundle.md#redact).

Failed extraction leaves the parent run summary and project memory unchanged.
The extractor's own logs and attempt records remain available. There is no
learning report to reopen for that run.

The report distinguishes successful extraction with zero new lessons from
skipped learning, where the proposal count is unknown. Crewplane normally
writes the receipt and summary to these paths.

- `.crewplane/execution-results/<artifact-key>/memory-learning.json`
- `.crewplane/execution-stages/<artifact-key>/logs/summary.md`

An artifact adapter can choose a different summary path inside the same run.
If a channel fails, the remaining report identifies surviving copies. An unsaved
proposal includes safely fenced, complete Markdown, its intended file and whether
to add it or replace an exact bullet. The original bullet's line number reflects
its position at extraction. Other edits can move it, so match the quoted text
and resolve any stated conflict before copying.
For an unconfirmed write, inspect the file first to
avoid applying the same lesson twice. Keep the bullet and its indented continuation lines together. If link-aware report formatting cannot be completed,
Crewplane displays the complete original Markdown literally with its source path;
this does not change the recorded save result.

The report retains confirmed saves and their last known locations even if a later
edit, organization or index refresh fails. The canonical Markdown remains the
source for future recall. Edit or delete it to correct project knowledge.

Reopen the original report with the `Artifact key` printed by `crewplane run`:

```sh
crewplane memory report --run <artifact-key>
```

This is read-only: it does not extract, save, repair, reorganize, refresh the
index or finalize a pending result. It displays the newest valid retained summary
or original receipt by preparation revision and then delivery revision. When both
revisions match, it shows the summary. After moving a project, recorded paths
still describe the original run.
If the receipt is missing, Crewplane uses the retained execution plan to
resolve links from the original summary location. If that location is unavailable,
the report shows relative links as written in the summary. Reopening a report
does not verify today's file locations. Historical reports are excluded from recall.

## Participation and version control

Removing the canonical directory disables the source. Recreate it or run
`crewplane memory init` to enable it again. Deleting a lesson does not erase it
from earlier plans, logs, backups, or active runs; these records can contain
sensitive data.

Track the canonical Markdown you want to share. Keep `.crewplane/memory-state/`,
the index, its sidecars, lock and temporary files, and execution artifacts
ignored. If the repository
ignores the whole `.crewplane/` directory, explicitly add the intended Markdown
files or adjust the parent ignore rules. Workspace-enabled runs require a clean
tracked checkout. See the [workspace guide](workspace-isolation.md).
