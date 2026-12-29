# Project memory

Project memory lets your workflows recall durable project lessons from editable
Markdown files in your checkout and automatically save new guidance learned
from runs. It is separate from any provider-native memory.

## Before you enable memory

Initializing `.crewplane/memory/` opts workflows in this checkout into recall
and learning by default. Understand four effects before turning it on:

- **Provider exposure:** Before a participating workflow runs, recall can send
  task inputs and candidate lessons to the memory provider. After the run,
  learning can send complete agent answers and current lessons to that provider.
  Crewplane excludes environment variable values, sensitive variable or item
  fields, and runtime outputs from recall, but you should still keep secrets
  out of task prompts, static inputs, and memory files.
- **Automatic writes:** After a run, Crewplane automatically saves compatible
  new lessons and verified replacements into `.crewplane/memory/` and leaves
  unresolved conflicts in the run report for manual review.
- **Workspace boundary:** Both internal memory workflows (recall and learning)
  disable workspace isolation and run from your **project root**, outside the
  parent workflow’s managed worktrees. Automatic Markdown updates write directly
  to your checkout. If `.crewplane/memory/` is tracked in Git, those updates
  can leave uncommitted changes that affect the next workspace-enabled
  clean-start check.
- **Trust boundary:** Recalled and learned lessons can be wrong; always verify
  them against current code and requirements. Memory is not a security
  boundary or a defense against malicious instructions inside recalled text,
  and providers may still have their own memory and filesystem access.

To turn recall and learning off for every workflow in the project, set
`settings.memory.enabled` to `false` in `.crewplane/config.yml`:

```yaml
settings:
  memory:
    enabled: false
```

This global switch overrides even an explicit `memory: true` in a workflow.
Existing lessons, local permissions, and run history stay intact, and setting
`enabled` back to `true` resumes memory.

When memory is enabled globally, you can still set `memory: false` on a
workflow to change its default or on a provider node to opt that node out. An
explicit `memory: true` on a node or imported workflow overrides an enclosing
default; see the [precedence rules](../reference/workflow-syntax.md#memory).
Keep in mind that opting a node out does not stop a downstream node from
repeating its output.

## Set up and run your first memory workflow

This walkthrough initializes project memory, adds a sample lesson, checks local
search, runs the packaged memory example, and inspects what was recalled and
learned.

### 1. Initialize `.crewplane/memory/`

Run all `crewplane memory` commands from your intended project root (they use
the current directory directly and do not search parent directories).

```sh
crewplane memory init
```

Crewplane creates `.crewplane/memory/MEMORY.md` without overwriting existing
notes. In an interactive terminal, it then prompts whether to download optional
numerical evaluation assets (currently about 4.6 GB to download and 9.8 GB of
free disk space in Crewplane’s external cache).

- **Press Enter (or `N`) to decline.** You still get local keyword search,
  workflow recall, and automatic learning without downloading anything.
- Pass `--yes` only when you want to authorize installing those optional
  maintainer evaluation assets without prompting.
- For noninteractive offline installation of those assets, pass both flags:
  `crewplane memory init --yes --from-dir PATH`.

On WSL2, some mounted Windows drives reject Linux's no-replace rename.
On these drives, creating a new memory or permissions file requires WSL
interoperability and `/mnt/c/Windows/System32/cmd.exe`. Crewplane uses the
Windows `ren` command to publish the complete file without overwriting an
existing one. If setup fails before creating the file, Crewplane removes
the empty memory directory it created.

Some Windows mounts give other WSL users access even when Crewplane requests
owner-only permissions. If the mount cannot protect `.crewplane/memory-state/`,
Crewplane keeps confirmed Markdown saves and reports that it could not grant
automatic edits. Use a checkout on the WSL Linux filesystem for private local
edit permissions.

### 2. Add a lesson in bullet format

Write one top-level Markdown bullet per lesson in `.crewplane/memory/MEMORY.md`
(or in [supported topic files](../reference/artifacts.md#project-memory)). Put
conditions and exceptions on indented continuation lines so they stay attached
to the advice. Prose outside bullets—including paragraphs under headings—is not
recalled. Keep an optional `# Project memory` title at the top of `MEMORY.md`;
other top-level prose can prevent automatic additions.

```markdown
# Project memory

- Retry a timed-out charge only when the request has an idempotency key.
  A charge may have completed before the client timed out.
- Use `save_unconfirmed` when a write may have started and readback
  cannot establish the outcome.
```

### 3. Verify local search and readiness

Test local search against your Markdown and check setup status:

```sh
crewplane memory search "retry charge"
crewplane memory doctor
```

`crewplane memory search` runs locally and matches words and identifiers
(queries such as `"retry charge"` or `"idempotency key"` match the first bullet
above). Expect output like:

```text
--- Project memory: historical evidence ---
Check against the current task and files.
Relative links are rebased to `.crewplane/memory/`.
Source: .crewplane/memory/MEMORY.md:3
- Retry a timed-out charge only when the request has an idempotency key.
  A charge may have completed before the client timed out.
--- End project memory ---

Retrieval: lexical (fts5).
```

`crewplane memory doctor` confirms whether project memory is enabled, whether
your Markdown is readable for local search, and whether optional evaluation
assets are installed.

### 4. Validate and run a memory-enabled workflow

If you initialized your project with `crewplane init`, Crewplane copied the
packaged
[project-memory-example.task.md](../../src/crewplane/example_templates/example-templates/project-memory-example.task.md)
workflow to
`.crewplane/workflows/example-templates/project-memory-example.task.md`. It
reviews a feature brief with frozen lessons in `assess` and opts out `handoff`
with `memory: false`.

- **Configure `codex` and `claude` first (required even in mock mode):** Fresh
  `crewplane init` projects uncomment only `agents.mock`, and Crewplane
  validates workflow provider references in every mode. Before validating or
  running this workflow:
  - **To try it in mock mode:** Uncomment the `codex` and `claude` profiles
    under `agents:` in `.crewplane/config.yml` (or copy the `mock` profile
    under both names) while keeping
    `settings.integrations.invoker.implementation: "mock"`. No provider CLIs or
    accounts are needed. In default mock mode, recall returns empty selections
    and extraction returns zero lessons; that is expected—see
    [Project Memory in Mock Mode](mock-validation.md#project-memory-in-mock-mode)
    for fixtures that exercise non-empty recall and saving.
  - **To run with real providers:** Follow
    [Provider setup](../getting-started/provider-setup.md#turn-mock-mode-onoff)
    to install and sign in to the provider CLIs, enable the `codex` and
    `claude` profiles, and switch
    `settings.integrations.invoker.implementation` to `"cli"` with
    `options: {}` (or edit the workflow to use profiles you already
    configured). By default, `assess`’s first executor (`codex`) also handles
    recall and learning; set `settings.memory.extractor` to pick another agent.

Validate the workflow first (`validate` and `run --dry-run` read Markdown
without changing project files), then run it:

```sh
crewplane validate .crewplane/workflows/example-templates/project-memory-example.task.md
crewplane run --no-live --tasks .crewplane/workflows/example-templates/project-memory-example.task.md
```

### 5. Inspect what was recalled and learned

Note the `Artifact key` printed by `crewplane run` and inspect:

- **Frozen recall selections:**
  `.crewplane/execution-stages/<artifact-key>/preflight/memory-selection.json`
  shows which lessons were selected for each participating role (and confirms
  that `handoff` was opted out).
- **Learning summary in the terminal:** Normal completion prints a
  **Project memory** section summarizing added, updated, already-present,
  unsaved, and unconfirmed proposals, for example:

  ```text
  3 proposals. 1 added, 1 updated, 1 already present.
  ```

- **Saved learning report and receipt:** Open
  `.crewplane/execution-stages/<artifact-key>/logs/summary.md` or
  `.crewplane/execution-results/<artifact-key>/memory-learning.json`, or reopen
  the report from the terminal anytime:

  ```sh
  crewplane memory report --run <artifact-key>
  ```

## How recall works

Before a participating workflow starts, Crewplane captures your current
Markdown once and prepares one batched recall request covering every
participating role.

- **What recall sees:** Workflow description, node ID, task text, eligible
  variables, and static file inputs (up to 32,000 characters per file).
  Reviewers inherit relevant executor context. Literal `foreach` items get
  per-item selections after sensitive fields are removed; runtime-generated
  collections share template selections.
- **How lessons are chosen:** One internal recall workflow asks the memory
  provider to choose applicable lesson IDs for all tasks. Small collections are
  sent in full; larger collections are shortlisted locally by keywords and
  identifiers. If the combined recall prompt exceeds the size budget, Crewplane
  warns and continues without recalled lessons.
- **What gets injected:** Crewplane renders the chosen Markdown locally in
  preference order, deduplicating equivalent bullets, up to five bullets and
  8,000 rendered characters per role by default (configurable via
  [`settings.memory`](../reference/configuration.md#settingsmemory)). If a
  bullet cannot fit with its conditions and exceptions, Crewplane tries the
  next one. Relative links resolve from `.crewplane/memory/`.
- **Freezing and reuse:** Selections are frozen into the execution plan, so
  later Markdown edits take effect on the next plan rather than mid-run.
  Crewplane can reuse a verified matching recall run even with `--force`, and
  retries an invalid historical recall once. If recall fails, Crewplane warns
  and runs the workflow without recalled lessons (learning can still run). A
  busy selector lock, cancellation, or unconfirmed cleanup stops the command.

An actual run or `memory search` may refresh the disposable local search cache
at `.crewplane/cache/memory-index.sqlite3` (created with owner-only
permissions; safe to delete anytime). If Markdown is unreadable or exceeds the
corpus or parser limits documented in the
[Artifacts reference](../reference/artifacts.md#project-memory), Crewplane
records a diagnostic and continues without recall.

## How learning saves and updates lessons

After recording the parent run result, finishing cleanup, and releasing the
execution lock, Crewplane verifies the retained outputs and runs one internal
extraction workflow. Both successful and failed workflows can supply evidence.

- **What learning sees** — The extractor learns from complete agent answers
  and cites them by ID. These include earlier review rounds and original
  reviewer qualifications. The extractor uses current lessons only for
  comparison. Task prompts and command logs stay local unless an agent
  includes them in an answer.
- **Provider and reasoning:** Both recall and learning default to the first
  participating executor, or `settings.memory.extractor` if set. With the
  built-in CLI invoker, Codex and Claude memory workflows default to `high`
  reasoning unless your agent command already sets reasoning or does not accept
  that argument.
- **What qualifies as a lesson** — The extractor proposes up to five rules
  that could change a future decision. Examples include a failure mechanism,
  an architectural constraint, an observed correction or an adopted project
  convention. It considers later corrections and disagreements and may return
  no lessons.
- **What Crewplane verifies** — Crewplane checks the sources and citations.
  The extractor judges the facts and whether the answers establish approval
  and satisfy its conditions. A pending condition leaves a proposed change to
  an existing rule unresolved. Learning works the same across providers,
  regardless of test names or command activity.
- **Verification warnings:** If a contributing invocation failed, run reports
  show a verification warning beside affected lessons while keeping the warning
  out of saved Markdown.

### What saves automatically vs. what waits for your review

Crewplane evaluates all proposals together before writing:

- **Saved automatically:** Compatible new lessons, and replacements backed by
  an explicit, verbatim project decision for the same scope targeting a unique
  bullet that Crewplane has local permission to edit.
- **Reported as already present:** Advice equivalent to an existing lesson
  (saved at most once).
- **Left unsaved for manual review:** Unresolved conflicts (the report shows
  the current rule with its file and line, the proposed rule, why they
  disagree, and the decision needed), ambiguous targets, duplicate copies
  elsewhere in memory, replacements that would break incoming Markdown links,
  or changes where source files were edited while extraction ran. A conflict
  also blocks any matching addition in the same batch, while unrelated
  proposals can still save.

### Local permissions and filing

Crewplane never replaces the guidance in your hand-written bullets or moves
them automatically. The only automatic edit that can touch a hand-written
bullet is updating an incoming Markdown link target when Crewplane files a
*different*, permitted bullet into a topic file; repairing that link never grants
Crewplane permission to replace or move the hand-written bullet.

- **How permissions are granted and retired:** A confirmed automatic save
  records a local edit permission for that exact bullet in
  `.crewplane/memory-state/permissions.json`. Manually editing the bullet, its
  enclosing heading, or introductory prose in its section makes the revision
  stop matching, so Crewplane will not overwrite your edited text. Crewplane
  permanently retires that permission once an enabled learning pass observes
  the change and persists the removal (even on a pass that saves nothing).
  Restoring the exact original text *before* an enabled learning pass observes
  and persists that loss—or while a permission-retirement warning remains
  unresolved—can leave the old permission active. Once a loss is persisted,
  pasting the old text back or rebuilding the search cache does not restore
  permission, and deleting run artifacts does not change permissions.
- **How to protect everything immediately:** Delete
  `.crewplane/memory-state/permissions.json` to protect all existing bullets
  from automatic guidance replacements and automatic moves (filing). Future
  automatic saves can still earn permissions for new bullets, and filing a
  newly permitted bullet can still update an incoming Markdown link target
  pointing to it. Never commit or restore an old permission file; if the file
  becomes unreadable or unsafe, Crewplane defers writes until you fix access or
  delete it.
- **Branch and checkout scope:** Permissions apply to one checkout and memory
  directory. In Git, they follow a named branch across commits (detached HEAD
  requires the exact same commit). Switching branches pauses those permissions
  until you return; the first new grant on another branch replaces the saved
  set.
- **Automatic topic filing:** After a confirmed save, Crewplane may move
  permitted bullets with a verified topic into an unambiguous existing topic
  file, or split a large file into a new topic file, while preserving lesson
  text and relative links. See the
  [Artifacts reference](../reference/artifacts.md#project-memory) for exact
  filing thresholds and file limits.

## Inspect reports and recover from issues

### Reopen a learning report

```sh
crewplane memory report --run <artifact-key>
```

`memory report` is strictly read-only: it displays the recorded report without
running extraction, writing Markdown, updating permissions, or checking whether
today’s files have moved since the original run. Historical reports are
excluded from future recall.

### Re-running an identical workflow (duplicate skip)

If you run a workflow that matches an earlier successful run, Crewplane skips
re-execution and reopens the historical learning report read-only—it does
**not** retry learning, even if learning failed or was skipped on the original
run. To retry learning, add `--force` to your original `crewplane run` command.
This reruns the entire workflow from the beginning.

### When extraction fails

A failed extraction leaves your project memory and the parent run summary
unchanged, and there is no learning report to reopen for that run.

- In an interactive terminal, Crewplane prints the failure reason, exit code
  when available, and the provider’s diagnostic (piped or redirected output
  omits the provider diagnostic; review provider output before sharing—see
  [Redact sensitive data](reproducible-support-bundle.md#redact)).
- **Check whether an extractor child ran:** Failures such as an unconfigured
  `settings.memory.extractor`, missing or altered retained evidence, an
  oversized evidence source, or an unavailable learning lock fail *before* an
  extractor workflow starts, so no extractor run directory or logs exist. Fix
  the config or workspace issue reported on the console. When an extractor
  child *did* start and timed out or returned invalid output, its own logs and
  attempt records remain under `.crewplane/execution-stages/`.
- After fixing the cause, add `--force` to your original `crewplane run` command
  to rerun the entire workflow and retry learning.

### Applying unsaved proposals and handling warnings

- **Unsaved proposals and conflicts:** The report includes complete fenced
  Markdown, the intended file, and whether to add or replace a bullet. For
  conflicts, Crewplane rechecks the existing rule when writing the report and
  labels each location:
  - **`Current guidance in <path> (line N)`** means Crewplane verified the
    rule at that location at report time (following line shifts or automatic
    moves from the same pass).
  - **`Location unconfirmed. Guidance at extraction in <path> (line N)`**
    means the rule changed or could not be re-verified after extraction, so the
    line number is historical.

  Non-conflict replacement proposals also list the bullet’s location at
  extraction time. In every case—especially when reopening an older report with
  `crewplane memory report`—match the quoted text before editing and keep each
  bullet together with its indented continuation lines. If automatic saving was
  refused because `MEMORY.md` had non-bullet top-level content, move that
  guidance into bullets first.
- **Unconfirmed writes:** Inspect the target file before applying the proposal
  manually so you do not duplicate a lesson that already landed.
- **Permission warnings:** Permission warnings are reported separately from
  save counts. If Crewplane could not confirm retiring an old permission, keep
  your manual edit in place (do not revert it to the previous text) until a
  later enabled learning pass succeeds in the same checkout without a
  permission warning—or delete `.crewplane/memory-state/permissions.json` to
  protect all existing bullets from automatic guidance replacements and moves
  immediately.
- **Interrupted topic moves:** A confirmed save survives a later filing or
  permission error, but an interrupted move can leave two copies without edit
  permission on either. Inspect the reported files, keep the copy you want, and
  fix any broken links manually.

## Version control and workspaces

- **Removing `.crewplane/memory/`** turns off automatic participation.
  To disable memory even for workflows and nodes that explicitly opt in, set
  `settings.memory.enabled: false`. Deleting a lesson stops future recall, but
  it does not erase text already stored in earlier run plans, logs, backups,
  or active runs.
- **What to commit vs. ignore:** Commit the shared Markdown files under
  `.crewplane/memory/` that you want your team to use. Keep
  `.crewplane/memory-state/`, `.crewplane/cache/`, lock and temporary files,
  and execution artifacts ignored. If your root `.gitignore` contains
  `.crewplane/`, replace it with `.crewplane/*` followed by `!.crewplane/memory/`
  on the next line, or force-add the Markdown files you want to share.
- **Workspace-enabled runs:** Because internal memory runs execute at the
  project root outside managed worktrees, automatic updates to tracked files
  under `.crewplane/memory/` will leave your checkout dirty. Review and commit
  or discard those updates before your next workspace-enabled run so the
  clean-start check succeeds. See [Workspace isolation](workspace-isolation.md).
