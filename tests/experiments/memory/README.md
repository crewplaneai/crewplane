# Project memory evaluation

## Markdown release decision

Workflow recall uses the packaged selector. Local search uses lexical retrieval, which met the eight-query checkout workload gates. The comparison harness exercises bounded hybrid reranking with verified numerical assets. Reranking missed the precision, corrected-version and warm-latency gates. The performance measurements used WSL2, an Intel Core i9-13900KF, Python 3.14.3 and the pinned CPU models. Earlier focused platform cases passed on arm64 macOS and on an arm64 LinuxKit guest with its own Linux kernel.

Seven current sections supply seven relevant fact–query pairs across eight prompts. The cold corpus contains an outdated v2 batch size and an XML importer procedure. The changed-file phase updates the v2 value from 18 to 12 and removes the importer from the indexed Markdown. A v1-only procedure recommends a conflicting batch size and remains indexed as a distractor. The grader checks the exact delivered assertions, exclusions and qualifications in the changed and warm phases. Two current prompts require abstention. Other prompts exercise identifiers, paths, paraphrases, multiple facts and checkout scope. Learning was disabled. Each condition had a budget of five complete lessons and 8,000 characters. The baseline runs the preserved record-overlap scorer from `876347bedceb` on the same cold and changed facts, qualifications and queries as Markdown retrieval. Warm reuse uses the changed-phase input. [Workload and gates](markdown-comparison.json)

The compact-bullet lexical replay preserves each source fact's subject in its advice. In both changed and warm phases it found all seven relevant candidates, delivered six of seven relevant facts in seven selections, retained their qualifications, and abstained on both irrelevant queries. The timing, token and multi-scorer comparisons below use the archived headed corpus. [Compact recall regression](../../unit/core/memory/test_experiment_diagnostics.py)

| Retrieval | Relevant candidates | Injection precision | Injection recall | Irrelevant prompts with injection | Budget exclusions | Injected tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Base commit record overlap | 7/7 | 7/11 | 7/7 | 0/2 | 0 | 1550 |
| No memory | 0/7 | — | 0/7 | 0/2 | 0 | 0 |
| Two-fact curated summary | 3/7 | 3/16 | 3/7 | 2/2 | 0 | 520 |
| Lexical | 7/7 | 6/7 | 6/7 | 0/2 | 0 | 538 |
| Hybrid without admission | 7/7 | 7/40 | 7/7 | 2/2 | 16 | 2292 |
| Bounded reranking | 7/7 | 6/9 | 6/7 | 0/2 | 0 | 641 |


The gates require at least 90% candidate recall, 85% injected precision and recall, exact correction and deletion behavior, preserved qualifications and zero irrelevant injections. Markdown lexical retrieval passed both transitions after refresh and on warm reuse. Record overlap and bounded reranking delivered the corrected v2 assertion alongside the v1 distractor and stopped delivering the deleted XML guidance. Record overlap matched the paraphrase and included an unrelated procedure in that answer. Markdown lexical and bounded reranking missed the paraphrase. Token totals use the pinned encoder tokenizer on the exact rendered text. [Per-query results and exact deliveries](markdown-results.json)

### Cost of planning

Five fresh lexical checkouts each went through cold, single-file changed and warm preparation. Each measurement covers eight role queries. Times below are median / inclusive p95 in milliseconds.

| Lexical phase | Prepare | Prepare, query and freeze |
| --- | ---: | ---: |
| Cold | 14.20 / 16.12 | 26.00 / 29.48 |
| Changed | 10.01 / 13.44 | 19.75 / 26.80 |
| Warm | 0.77 / 5.57 | 10.19 / 21.30 |

The eight record-overlap queries took 3.33 ms on the cold snapshot and 3.06 ms on the changed snapshot. These timings cover in-memory query construction, ranking and packing of accepted records.

In the numerical run the cold batch took 21.17 s and encoded eight sections. Refresh took 15.70 s, reused six vectors and encoded the corrected section. All three warm batches reused seven vectors. Warm retrieval took 16.69 / 17.81 s against a 10 s p95 limit. Across the five batches, query encoding took 0.22–0.44 s, keyword search 0.51–0.89 ms, reranking 6.83–8.46 s and rendering plus evaluation 3.97–5.19 ms. Peak resident memory was 355 MiB for the harness and 1,753 MiB for its largest child. The declared cap is 8 GiB. Cold preparation met the 120 s gate on this corpus.

Three separate compilations per condition exercised the eight-node planner, including validation, prompt staging and signatures. Full-plan median / p95 was 10.44 / 36.28 ms without memory, 30.30 / 32.98 ms with lexical recall and 15.52 / 17.70 s with reranking. [Timing samples and stage diagnostics](markdown-results.json)

### Paired coding, review and extraction

Two repetitions of the coding and review tasks used the warm-phase contexts, with the record-overlap scorer from `876347bedceb` as the reference. Every condition used `gpt-6.2-sol`, identical prompt placement, disabled tools and the same time budget. The coding grader ran the submitted function against v1, v2 and an unrecognized version. The review fixture gives the helper an existing deadline and an already timed-out charge. The deadline reset on line 2 and the resend without an idempotency check on line 3 each count as one defect. The return on line 4 is correct and reporting it counts as a false positive. The saved results record the reference commit, scorer and SHA-256 of each delivered context. [Task definitions and provider policy](markdown-trials.json) · [Per-trial results](markdown-trial-results.json)

| Context | Coding and review passes | Review false positives | Elapsed range, s | Input token range | Output token range |
| --- | ---: | ---: | ---: | ---: | ---: |
| Base commit record overlap | 4/4 | 0 | 2.8–3.6 | 12459–12511 | 9–38 |
| None | 0/4 | 0 | 2.6–4.6 | 12213–12270 | 7–76 |
| Curated | 0/4 | 0 | 2.9–4.4 | 12258–12319 | 7–89 |
| Lexical | 4/4 | 0 | 3.1–3.8 | 12288–12388 | 9–38 |
| Hybrid | 4/4 | 0 | 2.6–3.6 | 12449–12503 | 9–38 |
| Reranked | 4/4 | 0 | 2.9–4.3 | 12330–12386 | 9–38 |

Lexical, hybrid and bounded reranking matched the overlap reference on both paired gates. Both controls missed line 3 in both reviews and failed both coding trials. Every paired trial made zero tool calls. Token counts include provider-reported cached input. Subscription billing did not expose a per-trial charge. [Responses, usage and grading](markdown-trial-results.json)

### Extraction and batched-recall workload

The [workload](extraction-workload.json) exercises 32 extraction cases and four
batched recall cases. The runner (`extraction_trials.py`) uses the packaged
prompts and production input projection. Extraction receives complete ordered
answers with their IDs and current lessons. Cases include late corrections,
combined answers above 64 KiB, incidental implementation details, non-code
decisions, review qualifications and contradictory accounts. Conditional
approvals cover pending, partially fulfilled, confirmed and waived conditions.
One case requires both the original approval and a later answer confirming
that the proposed export limit fits the team's memory budget.

`structural_pass` checks the comparison decision, disposition, supplied
sections, answer citations and approval quotes. Abstention requires an empty
lesson list. The rejected policy case also accepts one cited `unsupported`
proposal. Both outcomes must leave memory unchanged. For matching responses
the runner checks publication in an isolated project, including Markdown bytes,
reports and local search.
Recall compares exact ordered selections by task, including empty selections.
The four recall cases pair Markdown link handling with event reading and use
the shared and role-specific instructions from the December 21 two-file
refactor. Each relevant lesson appears alone with distractors, both appear
together, and one case has only distractors. The tasks contain no extra hints
about which lessons apply.

Committed trial results for the current 36-case workload are not yet checked
in. The tracked [extraction-trial-results.json](extraction-trial-results.json)
file is an archived eight-record run (four earlier cases—`new`, `duplicate`,
`conflict`, and `unsupported`—with two repetitions each) recorded under an
earlier prompt and result schema; it does not measure the current 36-case
workload. Run `extraction_trials` below to generate fresh results for the
current workload, and inspect each response and `saved_markdown` against the
case’s `semantic_expectation` (scope, exceptions, limit direction, and approval
conditions). Structural passes alone do not establish semantic correctness.

### Archived local retrieval benchmarks vs. production selector acceptance

Keep two evaluation scopes distinct:

- **Archived local retrieval benchmark (`compare_markdown.py`):** Evaluates
  local lexical retrieval, hybrid fusion, and optional numerical reranking
  against the preserved overlap scorer (`876347bedceb`) on
  [markdown-comparison.json](markdown-comparison.json). Its planning-time loop
  patches `resolve_recall` to run local lexical or numerical selection instead
  of calling the production provider selector.
- **Production provider-selector acceptance:** The four batched recall cases in
  `extraction-workload.json` exercise the packaged provider selector prompt on
  a separate workload, not on `markdown-comparison.json`. Comparing the
  production provider selector directly against the preserved overlap scorer on
  `markdown-comparison.json` requires more than removing the
  `evaluate_captured_roles` patch (the helper `memory_config()` still selects
  the `mock` invoker):
  1. **Authenticated CLI config:** Configure
     `settings.integrations.invoker.implementation: "cli"` with an
     authenticated agent profile (matching the trial provider policy, plus
     `settings.memory.extractor` if separate from the first executor), and
     compile through the real `resolve_recall` path without patching it.
  2. **Cold, changed, and warm phases:** Run the eight-query workflow against
     the cold snapshot (`write_facts(..., initial=True)`), update the Markdown
     to the changed snapshot (`write_facts(..., initial=False)`), and repeat on
     the unchanged changed-phase snapshot for warm runs (distinguishing
     verified historical selector reuse from uncached selector latency).
  3. **Full gate evaluation:** Grade per-query deliveries with `measure_row`
     (injected precision and recall, irrelevant abstention, corrected version
     assertions, and preserved qualifications). Because model-selected
     `MemorySelection` results leave `ranks` empty, compute
     `candidates_relevant` (and candidate recall against
     `candidate_recall_min`) from the selector’s offered candidates for each
     target (`request.membership[target_id]` mapped through
     `request.section_ids` and `role.corpus.by_id` to fact titles—all checked
     lessons when they fit the candidate budget, or the per-target locally
     shortlisted candidates otherwise). Grade the `changed` and `warm`
     transitions against `cold` with `grade_transition` (v2 correction and XML
     deletion), and measure cold/changed/warm end-to-end latency (median and
     inclusive p95 against `cold_prepare_p95_seconds` and
     `warm_search_p95_seconds`), host/child peak RSS (against `peak_rss_bytes`),
     and rendered token counts.
  4. **Paired coding and review trials:** `paired_markdown.py` currently reads
     the archived `markdown-results.json` deliveries and the `conditions` list
     from `markdown-trials.json`. To verify `paired_task_success_regression_max`
     (and review false-positive parity) for the production selector, record its
     warm-phase rows under a new variant key alongside `original` in a
     comparison JSON, add that variant key to `conditions` in the trial policy,
     and run `paired_markdown.run(...)` with those inputs so the selector’s
     rendered contexts are graded head-to-head against `original`.
  Until such a shared-workload provider-selector run is recorded, treat
  `markdown-results.json` as local lexical/numerical benchmark evidence only,
  not production selector parity.

### Reproduce the benchmarks and trials

Prepare the optional verified runtime with `crewplane memory init --yes` (or
`--yes --from-dir PATH`) before running `compare_markdown`. Use the same local
assets and hardware for comparable timings. These opt-in commands write their
outputs to the chosen paths. The paired and extraction commands call the
authenticated provider named by the trial policy.

```sh
.venv/bin/python -m tests.experiments.memory.compare_markdown --output /tmp/markdown-results.json
.venv/bin/python -m tests.experiments.memory.paired_markdown --output /tmp/markdown-trial-results.json
.venv/bin/python -m tests.experiments.memory.extraction_trials --output /tmp/markdown-extraction.json
```

`compare_markdown` computes the `original` condition on each workload phase
using the preserved overlap scorer. `paired_markdown` reads the committed
comparison deliveries and reverses condition order for the second repetition.
The historical record-window capture requires the separate source snapshot
identified by its file hashes.

## Capacity and source fidelity

`inputs.read_history` accepts a **prepared canonical export**, not an upstream
dataset: `history_id` and an ordered `turns` list with `speaker`, `text`, and an
optional `source_date`. Only those fields enter conversion. Labels, questions,
answers, support annotations and other fields are ignored. An upstream adapter
must inspect and pin its actual dataset schema before producing that export.
Do not concatenate evaluator fields into turn text.

`convert_history(History(...))` uses one query-blind policy: each dialogue turn
becomes accepted record units in source order; oversized turns split into the
largest exact source prefixes fitting the real serialized record limit. Body
prefixes retain speaker and original date. Source slices bind exact Unicode
ranges and UTF-8 digests, including CRLF and empty turns. Synthetic acceptance
and its fixed timestamp are experiment scaffolding, not evidence of extraction,
human review, or source event chronology.

The returned capacity receipt records history identity, source/store digests,
every record byte size, total serialized store size and blocking overflow.
The historical record reference owns these serialization limits and uses the shared JSON encoder.
`require_production_snapshot()` refuses a blocked result. Retaining an oversized
conversion for diagnosis only supports diagnosing the reference conversion.
`recover_turn_texts()` checks exact source reconstruction.

## Historical reference

`overlap_query.py`, `overlap_reference.py`, and `overlap_rendering.py` preserve the
baseline from `876347bedceb127cc740ef0f4bfcc042e7f28be3`. The test-only `record_reference/` package preserves the record models, lifecycle,
record-window hybrid scorer and renderer used for historical comparisons. The original query allocation, evidence-locator relevance,
lexicographic overlap rank and whole-record rendering are intentionally retained
for comparison, not endorsed. Production must never import these files.

## Real-data evaluation prerequisites

The pinned production graphs have a separate boundary regression probe. Use a
development environment with the Crewplane client and its locked memory extra.
Supply the verified local model directory and a probe inventory.
Create this JSON file from independently verified publisher records; it is not
the release manifest. `inventory` is an array of objects with `path` (relative
to the model root) and `sha256` for each model file to check. `numerical_policy`
contains the installed versions of `onnxruntime_version`, `onnx_version`,
`tokenizers_version` and `numpy_version`; optional policy fields must match the
scorer's defaults. For example:

```json
{
  "inventory": [
    {"path": "encoder/model.onnx", "sha256": "<verified-sha256>"},
    {"path": "reranker/model.onnx", "sha256": "<verified-sha256>"}
  ],
  "numerical_policy": {
    "onnxruntime_version": "<installed-version>",
    "onnx_version": "<installed-version>",
    "tokenizers_version": "<installed-version>",
    "numpy_version": "<installed-version>"
  }
}
```

Replace the example entries with the complete verified model inventory and actual
versions. On Linux or WSL:

```sh
for phase in encoder reranker; do
  timeout 300s unshare --user --map-root-user --net \
    .venv/bin/python -I -B tests/experiments/memory/boundary_probe.py \
    <model-root> <publisher-inventory.json> "$phase" || exit
done
```

The probe checks the publisher file hashes, exact untruncated inputs, finite
outputs at 8,191 and 8,192 tokens, and omission at 8,193. It records the first
vectors or raw logits and process diagnostics under the production memory cap.
It uses a diagnostic identity with a fixed relevance cutoff. Release parity and
retrieval acceptance require the authenticated reference and bundle.

The `bge-m3-cpu-v1` release uses a raw reranker logit cutoff of `-8.0`.
In a maintainer check with four lessons (draining a work queue, atomic file
replacement, monotonic timeouts, and HTTP 429 retries), the best window of
each relevant lesson scored between `-7.16` and `-0.01`. The highest score
among the other lessons and four unrelated queries was `-8.75`. This small
check exercises admission and abstention. Recheck both through the installed
client when the model, passage format, or cutoff changes.

Run the same command with `--masked-batch` to compare the rewritten graphs
with the unmodified publisher graphs. The probe generates two-row batches
with a fixed shorter input and padded widths of 128 and 129, on either side of
the transition from one attention tile to two. It checks the right-padding
mask and compares both rows' FP32 encoder tensors and normalized CLS vectors,
or both raw reranker logits, at an absolute tolerance of `1e-5`. The JSON
records the observed per-row differences. This tolerance applies to the
regression probe. Release acceptance uses the producer's comparison criteria.

Real target evaluation is opt-in. It requires pinned datasets and evaluators,
a fixed answerer and prompt, calibrated assets and runtime, labeled oracle
evidence, and declared metrics, denominators, aggregation, budgets and failure
contracts. Use the declared capacity limits for the chosen representation. Count oracle evidence against its declared
delivery budget and distinguish reader or evaluator failure from an insufficient
budget. Oracle outcomes do not establish retrieval acceptance.

Run deterministic utility tests with:

```sh
.venv/bin/python scripts/run_tests.py --profile local --coverage off tests/unit/core/memory/test_benchmark_inputs.py
```

## Component and failure diagnostics

`components.candidate_variants` composes real BM25/identifier retrieval, validated
dense rankings, and the preserved record-window fusion on the same captured role. Its BM25-only
and dense-only comparisons keep identifier handling and fixed RRF/reservation
constant. `pack_candidates` preserves complete lessons and contributing evidence
using the reference frame and record renderer. These candidate comparisons
have **no learned admission**, and their `Delivery` receipts are not executable
production selections. Use the record-window capture for historical numerical reranking and `compare_markdown.py` for current reranking. Hold candidates
fixed while varying `max_records=5` versus `16` at `max_chars=8000`, then vary
characters separately. The pinned baseline remains a distinct old-behavior
reference, not a corrected component variant.

`diagnostics.support_receipt` measures complete annotated source ranges at
retained/candidate/admitted/packed stages and names the first loss. An annotation
can be covered by a union of overlapping windows. Use `delivered_sources` for the
packed stage: delivery includes whole lesson fields even when only a small
window nominated that lesson. No-evidence cases need their predeclared abstention
contract, not an invented zero-denominator support metric.

`OracleInput` requires the answerer/prompt/evaluator identity and actual rendered
sufficient evidence with an explicit character budget. It refuses over-budget
input instead of trimming. `OracleOutcome` distinguishes insufficient budget,
reader failure, evaluator failure, missing first answer/evaluation, and an
oracle-only evaluated result. It neither calls models nor defines an upstream
metric. Labels and oracle input never enter corpus conversion or retrieval.
These helpers are ready for supplied pinned cases; they do not establish real
reader feasibility or any benchmark acceptance.
