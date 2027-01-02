# Development Guide

This guide is for human contributors. AI-agent project guidance lives in `AGENTS.md`.

## Purpose

Use this document for local setup, repository layout, repeatable development workflows, and architecture references. Public user documentation starts at [docs/index.md](docs/index.md).

## Prerequisites

- Python 3.13+
- `uv` (required for maintained development and test commands)
- `pip` (required)
- Node.js 18+ and `npm` when working on the npm wrapper

## Supported Platforms

Crewplane supports Python 3.13 and newer on Linux, macOS, and WSL when the
configured provider CLIs are available on that platform. Native Windows is not
supported; use WSL on Windows hosts.

Pull requests and pushes to `master` run the full applicable test suites on
Linux, macOS, and native Windows with Python 3.13 and 3.14. The six jobs can
run in parallel. The Windows jobs also check both installed wheels.

The tmux live dashboard requires `tmux` and is intended for Unix-like
environments. WSL supports the same tmux live mode as Linux.

## Setup

```bash
cd crewplane
make setup
```

`make setup` installs the editable project and development dependencies from
`uv.lock`. For shuffled profiles (`pr-313` and `nightly-shuffle`), run
`make setup TEST_PROFILE=pr-313` to include the `stress` extra.

## Local Workflows

```bash
make test         # full suite with separate statement and branch coverage floors
make coverage-check COVERAGE_REPORT='test-results/<invocation>/coverage.json'
make typecheck    # strict type checking for package and fixtures
make lint         # project-env ruff check src tests scripts
make format       # modifies files: ruff import fixes + format src tests scripts
make format-check # project-env ruff format --check src tests scripts
make check        # lint + format-check + typing + uv pin check + core and dots-host tests
make dots-host-check # install optional local bridge and run its protocol tests
make uv-bootstrap-check  # verify all pinned uv versions and checksums agree
make uv-bootstrap-update # update all uv pins and checksums to the latest release
make help         # list package and release targets
make clean        # remove caches and build artifacts
make uninstall    # uninstall package from current environment
```

For code changes, run focused tests for the affected behavior and its consumers.
Use `make check` when focused checks cannot cover the change's impact or when
reproducing the full development checks. CI and release gates still apply.

For prose-only documentation changes, inspect affected links, paths, commands,
and examples without running application tests. Validate executable examples
and workflow templates according to their behavior. Run additional automation
or packaging checks below when those areas are affected. Use `make format` when
formatting needs correction; it modifies files.

### Test suite contract

Local, CI, nightly, and release validation share test execution and package
acceptance checks; use the profiles and package commands below to reproduce the
relevant checks locally.

By default, `make test` and `make check` enforce the separate statement and branch
coverage floors in [pyproject.toml](pyproject.toml). Use `--coverage off` for
[focused test runs](#testing-expectations). See the
[validation policy guidance](AGENTS.md#validation-expectations) when changing
shared defaults or CI budgets.

The optional Dots host plugin has a separate suite. `make dots-host-check`
installs it and runs its tests. This suite also runs in `make check` and the
Linux and macOS CI jobs. `make test` runs only core tests.

Linux CI measures coverage and uses a fixed shuffle seed on Python 3.13.
The macOS jobs use `--profile nightly --suite all` to run without coverage.
Nightly runs the Python 3.13 core suite on Linux with a fresh shuffle seed
from the workflow run ID. Both workflows also run the same
[focused race tests](#testing-expectations).

Use `--total-timeout` to override the overall test time limit or `--timeout` to
limit pytest only; both accept seconds. For temporary coverage overrides, use
`--statement-floor` and `--branch-floor`, or the Make variables
`STATEMENT_COVERAGE_FLOOR` and `BRANCH_COVERAGE_FLOOR`.

Inspect validation defaults and CI time limits:

```bash
python scripts/validation_policy.py
```

Git fixtures require Git 2.34.1 or newer. Dependent tests skip locally if it is
unavailable; CI profiles fail. Set `CREWPLANE_REQUIRED_GIT=1` to require it locally.

The test launcher excludes inherited provider settings and credentials, Python
import overrides, pytest options, and coverage settings. It retains the tool search
path; `GIT_FLOOR_BIN`, when set, takes precedence. Tests use isolated home,
configuration, cache, and temporary directories. To prevent Git from discovering
the source repository from these directories, ensure the system temporary directory
is outside the checkout, including when setting `TMPDIR`, `TEMP`, or `TMP`.

Select a CI profile with `make test TEST_PROFILE=pr-313`, or force serial execution
with `make test TEST_ARGS='--workers 0'`. Use `make test TEST_ARGS=--help` for all
profiles and options.

Each run prints its `test-results/<profile>-<id>/` directory and a reproduction
command, also saved in `metadata.json`. Check `pytest.log` (or `dots/pytest.log`
for the plugin suite) for failures. Reproduce with the same Python version,
locked dependencies, and platform. For a synthetic nested scenario, rerun its
containing test to supply the scenario values. Successful runs remove their
execution directories; failed runs retain them. When available, metadata records
their locations. To recheck coverage, use the `make coverage-check` command above
with that run's directory name.

For packaging changes, build and validate the development artifacts:

```bash
make package-build
uv run --locked --extra dev twine check dist/*
make wheel-typecheck
make install-smoke
```

To reproduce CI package checks, run
`uv run --locked --extra dev python scripts/run_package_checks.py --profile ci`.
Use `--profile testpypi` or `--profile windows` for those jobs. Logs and results
are saved in `test-results/package-<id>/`.

Use `make package-check` after [release preparation](#1-prepare-and-validate),
when the Homebrew formula checksum has been regenerated for the source archive.

## Repository Automation

GitHub Actions, issue templates, label automation, and community files are
tailored for the public `crewplane` repository. The commands below cover full
repository-automation validation. For local changes, select checks for the
affected files and behavior: use `make actionlint` for workflow definitions and
applicable pre-commit hooks for changed files. Run `make check` when the broader
checks described in [Local Workflows](#local-workflows) are needed:

```bash
make setup
make check
make actionlint
uvx pre-commit==4.6.0 run --all-files --show-diff-on-failure
```

The full repository-automation check uses `uvx` for pinned pre-commit execution.

Current CI policy:

- Default branch: `master`.
- The supported platform matrix is defined in
  [Supported Platforms](#supported-platforms).
- Production PyPI and npm publishing is local-only. Follow the
  [Release Workflow](#release-workflow). After `make release` publishes the
  packages and Git tag, the source repository's release Action publishes the
  GitHub Release and opens the Homebrew pull request.
- Workflow actions and `uv` are version-pinned. `packaging/uv-bootstrap.json`
  is the source of truth for the `uv` version and installer checksums. The
  updater generates `packaging/uv-bootstrap-version.txt` from this manifest for
  workflows; do not edit the generated file directly. This keeps scheduled
  updates from rewriting workflow definitions.
- CI checks uv bootstrap metadata before starting lint and the test matrices.
  Package acceptance requires lint, all three platform matrices, and every race
  job to succeed.
  If Dependabot bumps the workflow pin first, the updater synchronizes the
  metadata after CI completes and dispatches CI on the corrected commit.
  Weekly and manual updater runs remain available for recovery.

Operational notes:

- `pr-labeler` labels pull requests from branches in this repository.
  Dependabot sets its own labels.
- Label definitions synchronize on `master` when `.github/labels.json` changes;
  manual dispatch can intentionally prune labels that are no longer declared.
- Before running `.github/workflows/testpypi.yml`, create the `testpypi` GitHub
  environment under `Settings -> Environments`, then register a free pending
  publisher at <https://test.pypi.org/manage/account/publishing/> with project
  `crewplane`, owner `crewplaneai`, repository `crewplane`, workflow
  `testpypi.yml`, and environment `testpypi`. Register the same publisher for
  `crewplane-ollama`, which is uploaded by the same workflow. No repository
  secret is required.

## Cleanup and Deletion

For runs that created managed workspaces, clean up their caches before deleting
run records or `.crewplane`. Preview the intended scope from the originating
Git checkout, with its configuration and a valid HEAD commit:

```bash
uv run --extra dev crewplane cleanup workspaces --dry-run
```

Follow the [cleanup guide](docs/guides/cleanup.md) to remove the selected caches
and inspect the result. Keep configuration and run records for any entries
cleanup skips; resolve those entries before a complete reset. Workspace cleanup
uses these records to verify ownership and eligibility, and caches can live
outside the project directory.

After workspace cleanup, archive or delete the corresponding run records under
`.crewplane/execution-stages/` and `.crewplane/execution-results/`. A full reset
also deletes the authored config and workflows under `.crewplane`; preserve any
that you intend to reuse before removing that directory.

Development caches and build artifacts have a separate cleanup command:

```bash
make clean
```

Use `make uninstall` to uninstall the package from the development environment.

## Project Structure

```text
crewplane/
├── src/
│   └── crewplane/
│       ├── cli/            # CLI command surface, run helpers, cleanup, templates
│       ├── core/           # Config/workflow schemas, parsing, composition, preflight
│       ├── architecture/   # Stable integration contracts, loader, registry
│       ├── adapters/       # Built-in integration implementations
│       ├── bootstrap/      # Composition root for runtime components
│       ├── runtime/        # Agent invocation and workflow execution
│       ├── artifacts/      # Output directories, manifests, results, resume, workspace state
│       ├── observability/  # Runtime event model, layout/rendering, tmux dashboard
│       ├── example_templates/ # Files copied into projects by crewplane init
│       └── resources/         # Internal package data, including built-in workflows
├── plugins/                # Independently packaged extensions
├── tests/
├── docs/                   # User and architecture documentation
├── pyproject.toml
├── Makefile
├── AGENTS.md
└── DEVELOPMENT.md
```

## Version Sources

| Source | Governs | When to change |
| --- | --- | --- |
| `project.version` in `pyproject.toml` | Installable package version | Every published release |
| `SCHEMA_VERSION` in `src/crewplane/version.py` | Config, workflow, and preflight plan schemas | Incompatible changes to supported user-authored config or workflows |

Generated templates use `SCHEMA_VERSION`. Ordinary releases and backward-compatible
changes do not require a schema bump. During public alpha (`0.x`), support only the
current schema; persisted run artifacts are disposable and need no migrations.

## Provider Model Defaults

The [config template](src/crewplane/example_templates/config.yml) is the source
of truth for shipped provider models. Verify changes against the provider
documentation linked there and preserve intentional omissions. Existing project
configs and workflow overrides retain their values.

Run `make provider-defaults-check`; model changes should
require no synchronized test edits. Use the [package checks](#local-workflows)
to validate distributions. These checks do not verify live model access.

## Release Workflow

Production releases publish PyPI, npm, and the Git tag locally. The release
Action then publishes the GitHub Release and opens a Homebrew pull request for
the newest stable release. Publishing the tested bottles remains a manual
`brew pr-pull` step.

### 1. Prepare and validate

Update the version in `pyproject.toml` and add its section to `CHANGELOG.md`
with any notable user-facing changes. When the Ollama plugin changes, also bump
its version in `plugins/crewplane-ollama/pyproject.toml` and ensure the core
dependency accepts it. `make release-prepare` refreshes `uv.lock` from the project
metadata before preparing the release artifacts.

Review the changelog, then prepare the
release with npm installed:

```bash
make release-prepare
```

Review, commit, and push the version change and generated metadata to `master`.
Then validate from the clean, synchronized checkout:

```bash
make release-check
```

Both commands must pass before publication. Release validation checks that the
wheel and source distribution contain the same memory release profile as the
checkout. Preparation stops if the target version already exists on PyPI or npm.
Some install checks may be skipped when optional local tools such as `pipx` or
Homebrew are unavailable; review the skip messages before continuing.

### 2. Publish packages and the Git tag

After `make release-check` passes, configure the PyPI and npm credentials, then
run:

```bash
make release
```

Confirm the exact version when prompted. A successful run publishes the Ollama
plugin to PyPI before Crewplane, publishes npm with the `latest` dist-tag, and
pushes the annotated Git tag. PyPI credentials must permit uploads to both
projects. Existing plugin artifacts are verified and reused; changed artifacts
require a new plugin version.

For a non-interactive npm release that requires two-factor authentication, set
`NPM_PUBLISH_OTP` or `NPM_OTP`. A separate npm `latest` recovery uses
`NPM_DIST_TAG_OTP` or `NPM_OTP`.

### 3. Publish the GitHub Release

After `make release` pushes the tag, run the source repository's `release`
GitHub Action from `master`. Enter the full Git tag, including the `v` prefix:
for package version `0.1.4`, enter `v0.1.4`.
Dispatch it before `master` advances; the tag must point to the currently
selected `master` commit.

The Action publishes the GitHub Release. For the newest stable release, it also
automatically opens a pull request in `crewplaneai/homebrew-crewplane`.

### 4. Publish the tested Homebrew pull request

1. Wait for both the macOS and Linux `brew test-bot` checks to pass and upload
   their bottles.
2. Do **not** click the pull request's normal Merge button.
3. In `homebrew-crewplane`, run the `brew pr-pull` Action with:

   - The pull request number.
   - Preferably the pull request's current head SHA, which prevents publishing
     a revision that was not tested.

The `brew pr-pull` Action collects the tested bottles, updates the formula's
bottle metadata, and pushes the completed release to `main`.

### Recover an interrupted release

Recover from the commit validated by `make release-check`, using the same
prepared artifacts. Fix the reported problem, then rerun the affected target:

```bash
make release-pypi
make release-npm
```

These targets verify existing uploads and complete missing publication steps.
Use `make release-npm` to repair a stale `latest` tag; it refuses to replace a
newer release. Once both registries are complete, rerun `make release` to finish
the Git tag. Do not run `make clean` or `make release-prepare` during recovery.

### TestPyPI

Use `.github/workflows/testpypi.yml` for TestPyPI Trusted Publishing. It publishes
Crewplane and its default plugins from the selected ref. Each distribution needs
a version that has not been uploaded to TestPyPI; the workflow stops on an
existing version.

## Module and Test Map

Use this map to locate implementation entry points and affected tests. Change-specific
constraints live in [AGENTS.md](AGENTS.md#change-guidance).

### CLI surface

- Main entrypoint: `src/crewplane/cli/app.py`
- Supporting run flow: `src/crewplane/cli/run/` plus the `src/crewplane/cli/workflow_runner.py` facade
- Cleanup command surface: `src/crewplane/cli/cleanup.py`
- Path resolution and scaffold helpers: `src/crewplane/cli/paths.py`, `src/crewplane/cli/templates.py`
- Expected tests: `tests/integration/cli/`, plus any affected unit tests under `tests/unit/`

### Workflow schema, parsing, and composition

- Core files: `src/crewplane/core/workflow/models.py`, `src/crewplane/core/workflow/markdown/`, `src/crewplane/core/workflow/loading.py`, `src/crewplane/core/workflow/composition/`, `src/crewplane/core/workflow/validation/`, `src/crewplane/core/preflight/`
- Expected tests: `tests/unit/core/workflow_loading/`, `tests/unit/core/workflow_composition/`, `tests/unit/core/workflow_validation/`, `tests/unit/core/preflight/`, and relevant `tests/integration/cli/` coverage

### Config and provider invocation

- Core config: `src/crewplane/core/config.py`, `src/crewplane/core/workspace/settings.py`, `src/crewplane/core/token_budget.py`
- Runtime invoker path: `src/crewplane/runtime/agent/`
- Built-in invokers: `src/crewplane/adapters/invokers/`
- Expected tests: `tests/unit/core/test_config.py`, `tests/integration/runtime/agent/`, `tests/integration/adapters/test_invoker_cli.py`, and `tests/integration/adapters/mock_invoker/`

### Runtime execution

- Workflow scheduler: `src/crewplane/runtime/execution/workflow/__init__.py`
- Stage execution: `src/crewplane/runtime/execution/parallel.py`, `src/crewplane/runtime/execution/sequential.py`, `src/crewplane/runtime/execution/consensus.py`
- Expected tests: `tests/integration/runtime/execution/`, `tests/integration/cli/test_workflow_runner.py`, and affected `tests/unit/runtime/` coverage

### Adapters and architecture boundaries

- Port contracts: `src/crewplane/architecture/ports/`
- Alias registry: `src/crewplane/architecture/registry.py`
- Loader: `src/crewplane/architecture/loader.py`
- Composition root: `src/crewplane/bootstrap/container.py`
- Expected tests: `tests/integration/architecture/`, relevant `tests/integration/adapters/`

### Plugins

- Public CLI capability API: `src/crewplane/adapters/invokers/cli_invoker/__init__.py`
- Registration and package identity: `src/crewplane/adapters/invokers/cli_invoker/provider_registrations.py`
- Plugin packages: `plugins/`, including `plugins/crewplane-ollama/`
- Expected tests: `tests/unit/adapters/invokers/cli_invoker/`, `tests/integration/adapters/ollama/`, `tests/integration/adapters/test_cli_provider_lifecycle.py`, and CLI provider tests under `tests/integration/architecture/`

### Artifacts, manifests, and templates

- Core files: `src/crewplane/artifacts/manager.py`, `src/crewplane/artifacts/directory_manager.py`, `src/crewplane/artifacts/generated_files/`, `src/crewplane/artifacts/locks/`, `src/crewplane/artifacts/results/`, `src/crewplane/artifacts/resume/`, `src/crewplane/artifacts/workspace/`, and `src/crewplane/core/preflight/`
- Built-in implementation: `src/crewplane/adapters/artifacts/filesystem.py`
- Expected tests: `tests/unit/artifacts/`, `tests/integration/adapters/test_artifacts_filesystem.py`, and affected `tests/integration/cli/` coverage

### Observability and tmux UI

- Core files: `src/crewplane/observability/`, `src/crewplane/adapters/ui/`
- Expected tests: `tests/integration/observability/`, `tests/unit/observability/`, `tests/integration/adapters/test_ui_tmux.py`, `tests/integration/adapters/test_ui_null.py`

## Testing Expectations

- New behavior must include tests.
- Bug fixes must include regression tests.
- Keep tests deterministic and filesystem-local.
- Mark individual tests with `@pytest.mark.race` when they exercise a specific
  concurrency or cancellation interleaving and assert the affected invariant.
  Use controlled synchronization and bounded cleanup. Run them with
  `make test TEST_PROFILE=race` to reproduce one iteration. CI and nightly
  use the same [race workflow](.github/workflows/race-tests.yml) on Linux and
  native Windows with Python 3.13. Each iteration runs serial pytest in a
  separate job so repetitions can run in parallel. The validation policy in
  `pyproject.toml` sets the iteration count per platform and the time budget
  per job. The artifact name identifies the platform and iteration.
- Integration implementations must include contract tests under `tests/integration/architecture/` and adapter tests under `tests/integration/adapters/`.
- Production code and typing fixtures must pass strict mypy via `make typecheck`;
  CI also validates the built wheel's public typing.
- Coverage requirements are defined in the [test suite contract](#test-suite-contract).

Examples of focused test runs:

```bash
uv run --locked --extra dev python scripts/run_tests.py --profile local --coverage off tests/integration/cli/test_workflow_discovery_and_init.py
uv run --locked --extra dev python scripts/run_tests.py --profile local --coverage off tests/unit/core/workflow_composition tests/unit/core/workflow_validation
uv run --locked --extra dev python scripts/run_tests.py --profile local --coverage off tests/integration/adapters/mock_invoker tests/integration/architecture/test_container.py
```

## Mock Invoker Local Validation

Use the `mock` invoker integration for deterministic orchestration and UI checks without provider CLI calls:

```yaml
settings:
  integrations:
    invoker:
      implementation: "mock"
      options:
        delay_seconds: 0.25
        observation_delay_seconds: 5
        output_mode: "lorem"
        seed: 42
```

`output_mode: "lorem"` also auto-emits a deterministic findings block for non-reviewer nodes that declare `findings: true`, so findings-based workflows can be exercised locally without hand-written fixtures. `echo` mode is exact for non-reviewer invocations, and fixture-backed `file` output is always exact; those authored outputs must include the findings block themselves when needed. Reviewer invocations in `echo`, `lorem`, and missing-fixture fallback paths emit a deterministic no-findings review contract.

`observation_delay_seconds` keeps mock runs visibly active in the live dashboard for a few seconds by default; set it to `0` when a test or local check should complete immediately.

Manual validation flow:

1. For a new validation project, run `<checkout>/.venv/bin/crewplane init` in that project's directory, replacing `<checkout>` with the absolute path to this source checkout. Use that same absolute CLI path for the following steps in another project. `init` preserves existing files, so verify that the selected config uses the mock invoker before running a workflow.
2. Run `uv run --extra dev crewplane validate`, then `uv run --extra dev crewplane run --dry-run`.
3. Run `uv run --extra dev crewplane run --no-live` with the mock invoker. Omit `--no-live` when checking the live UI.
4. Confirm node transitions (`pending -> running -> succeeded/failed`) in the CLI or tmux UI.
5. Validate generated artifacts under `.crewplane/execution-stages/` and `.crewplane/execution-results/`, including findings artifacts for findings-enabled nodes, run-root logs in `.crewplane/execution-stages/<workflow>-<run_id>/logs/`, and review-loop status artifacts in `<node>/review-state/review-loop-status.json` when a node uses sequential executor/reviewer review rounds. When affected, confirm manifest dedupe behavior against the intended `workflow_signature` rules.
6. If using `output_mode: "file"`, verify fixture fallback order, `strict_file_mode` behavior, and optional `<fixture>.mutations.json` sidecars when testing artifact-drift handling, workspace checkout mutations, or prompt sentinel requirements.

## Coding Standards

Follow the canonical [coding standards](AGENTS.md#coding-standards) and
[change guidance](AGENTS.md#change-guidance) in `AGENTS.md`.

## Maintaining Agent Guidance

When changing agent behavior rules, verify the change with a representative
task in a fresh session. Confirm that the intended instructions load and the
checks match the task scope. Revise rules in response to observed failures, and remove
obsolete or duplicated guidance. Record any behavior that could not be verified
in the handoff.

## Architecture References

See the [architecture guide](docs/architecture/index.md) for module boundaries and
runtime contracts.

## Adapter Authoring

1. Implement the relevant port contract under `src/crewplane/architecture/ports/`.
2. Register an alias in `src/crewplane/architecture/registry.py` or use a dotted path override in config.
3. Add adapter behavior tests under `tests/integration/adapters/`.
4. Add architecture wiring tests under `tests/integration/architecture/`.
5. Run focused adapter and architecture tests.

### CLI capability packages

External CLI providers use the public `CliProviderCapability` contract in
`crewplane.adapters.invokers.cli_invoker`. Keep independently buildable packages
under `plugins/`, register their exports through
`settings.integrations.invoker.options.providers`, and follow the adapter test
requirements above.

`make check` includes plugin sources. With package-index access, run
`make ollama-package-check` to install the core and Ollama wheel and source
archives into separate isolated environments. The check launches the installed
agent outside the checkout against a scripted local HTTP server, verifies a real
command exchange without the original Ollama CLI, and checks external-consumer
typing. It requires access to the package index for build/install dependencies.
For changes to the Ollama integration, also verify
readiness, output handoff, failure handling, and cancellation with a live model
on Linux and macOS.

`make package-build` builds Crewplane and the default plugins declared under
`tool.crewplane.release.plugins` into `dist/`. The core source archive includes
their sources so Homebrew can install them in its managed environment. Install
checks use these local wheels; release publication verifies and uploads the
plugin distributions before the core distribution.

## Project memory validation

A standard installation initializes Markdown and searches it offline. Workflow
recall can call the configured memory provider.
`crewplane memory init --yes` optionally provisions the verified numerical
runtime outside the checkout for maintainer evaluation. Deterministic tests use
the dev extra and fixture bundles. For numerical development only, run
`uv sync --locked --extra dev --extra memory`. Keep reference-model and conversion tools in a separate
environment. The installed client supplies the scorer code. Its isolated
interpreter loads dependencies from the release's hash-pinned wheels.

### Updating the memory release profile

1. When changing the models or numerical policy, check the encoder and reranker
   revisions, size, SHA-256 and download URLs against publisher records.
   Exercise the candidate relevance cutoff on relevant paraphrases and unrelated
   queries. Keep calibration and benchmark inputs in maintainer validation.
2. Refresh the dependency wheel locks for each supported platform and Python
   minor. Verify wheel tags, transitive requirements, sizes and digests with a
   clean installation. Check the stated download and disk requirements.
3. Commit the verified inventory, cutoff and wheel locks in
   `src/crewplane/resources/memory/release-profile.json`. Build the offline bundle
   from its manifest, listed model and tokenizer files, and the selected runtime's
   wheelhouse. Follow [release preparation and validation](#1-prepare-and-validate)
   to check that the wheel and source distribution contain the same profile.

### Production acceptance

Repeat the relevant checks when changes to memory behavior, release assets, or
validation environments invalidate earlier acceptance evidence.

1. **Standard offline and mock checks (Linux, macOS, WSL):** On a fresh
   standard installation, run `crewplane memory init` offline (declining the
   optional evaluation download) and edit `.crewplane/memory/MEMORY.md`. Run
   `crewplane memory search` and inspect an opted-in mock workflow’s frozen
   prompt. Confirm that `validate` and `run --dry-run` leave the checkout
   byte-for-byte unchanged.
2. **Learning, conflicts, and cache lifecycle:** Verify a compatible save and
   an unresolved conflict, inspect the reports in `logs/summary.md` and
   `memory-learning.json`, and reopen the run read-only with
   `crewplane memory report --run <artifact-key>`. Verify deleting
   `.crewplane/cache/memory-index.sqlite3`, cold rebuild, and changed-file
   refresh.
3. **Optional numerical evaluation runtime (archived retrieval benchmark):**
   Exercise optional installation separately using `--yes` or a verified
   offline bundle (`--yes --from-dir PATH`) into an empty cache outside the
   checkout. Record platform, Python, wheel, and model identities, and measure
   warm vector reuse with `tests/experiments/memory/compare_markdown.py`. Note
   that `compare_markdown.py` patches out the production provider selector to
   benchmark local lexical and numerical reranking against the preserved
   overlap baseline on the archived checkout workload.
4. **Production provider-selector and extraction acceptance:** Exercise the
   packaged provider selector and extraction workflows with an authenticated
   provider (`tests/experiments/memory/extraction_trials.py` for the extraction
   and batched-recall suite). When claiming retrieval acceptance for the
   production provider selector against the preserved pre-change overlap
   scorer, compare both on the **same** held-out workload under predeclared
   quality, latency, and memory gates (the current `compare_markdown.py`
   harness does not run the provider selector on its workload). Record
   committed results, paired coding/review outcomes, and any unverified
   environments or comparison gaps in
   [evaluation results](tests/experiments/memory/README.md).
