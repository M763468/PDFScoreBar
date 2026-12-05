# Engine Structured Telemetry Contract

[日本語](ENGINE_TELEMETRY.ja.md)

> **Status: Issue #339 structured telemetry contract layered on Engine Job Contract v1.**
>
> The serialized job/result/error boundary is defined by
> [ENGINE_JOB_CONTRACT.md](ENGINE_JOB_CONTRACT.md), and terminal lifecycle semantics by
> [ENGINE_JOB_LIFECYCLE.md](ENGINE_JOB_LIFECYCLE.md). This document defines the stable progress,
> coarse timing, and optional resource-observation vocabulary used by engine callers.

The reusable implementation is src/pipeline/engine_telemetry.py. The current config-first
run_pipeline() can emit the same structured events when explicitly requested. It remains the
config-first runner; src.pipeline.engine_executor.PipelineJobExecutor is the separate v1 adapter.

## 1. Design boundary

Structured telemetry is an engine observation surface. It must not become an alternate execution
contract or require callers to parse pipeline.log.

The contract separates three layers:

1. **public progress events** — small, stable ProgressEvent records suitable for a CLI, worker,
   desktop app, or service adapter;
2. **compact job telemetry summary** — stage wall times and optional resource peaks suitable for a
   JobResult.resources projection or debug artifact;
3. **developer profiling/traces** — detailed Issue-specific traces, CUDA profiling, subprocess logs,
   and internal paths. These remain diagnostic and are not public progress fields.

Telemetry must not change detector, HOMR, grouping, numbering, MMR, correction, or artifact
publication semantics.

### 1.1 Acceptance versus engine start

The v1 engine progress stream begins when engine execution starts. Its first job-level event is
`job_started`; there is intentionally no `job_accepted` `ProgressKind`.

Request admission/acceptance belongs to the caller, worker, queue, or future service wrapper. Such a
wrapper may expose an accepted/queued state in its own lifecycle, but it must not serialize that
wrapper state as a new v1 engine `ProgressEvent` kind. This keeps queue admission semantics outside
the one-job engine contract while making the accepted -> started boundary explicit for external
adapters.

## 2. Stable ProgressEvent vocabulary

Issue #339 does **not** add new v1 enum or stage-registry values. The existing closed v1 vocabulary
remains authoritative.

Event kinds:

- job_started;
- stage_started;
- stage_progress;
- stage_completed;
- job_succeeded;
- job_review_required;
- job_failed;
- job_cancelled.

Stage IDs:

- job;
- input_validation;
- pdf_render;
- score_detection;
- measure_construction;
- measure_number_recognition;
- correction_application;
- numbering;
- artifact_materialization.

These are caller-facing work units, not internal function names. Dense detector subprocess names,
model filenames, run-directory names, and Issue-specific profiler span names must not become
required progress fields.

### 2.1 Additive v1 telemetry fields

Issue #339 adds two optional fields to ProgressEvent:

- elapsed_ms: non-negative integer wall-clock elapsed time for a completed coarse span or terminal
  job event;
- detail_code: non-empty namespaced machine-readable detail for an event.

Both are additive v1 fields under the compatibility policy in ENGINE_JOB_CONTRACT.md. Readers must
continue to work when either field is absent.

detail_code is intentionally an open string namespace. Consumers may recognize documented codes,
but must tolerate unknown future codes without treating them as a contract-version failure.

Current config-first codes include:

| Code | Meaning |
| --- | --- |
| pdf_render.page_prepared | one rendered/resized in-memory page is prepared; emitted immediately after that page render completes |
| detection.source_generation_and_scoring | coarse dense/standard detection span |
| detection.sr_completed | the batch of upscaled score images has been prepared and verified; score recognition continues |
| detection.source_page_completed | one page's detector source data has been collected and verified; score_detection continues |
| measure_construction.page_completed | one page completed base construction/numbering work |
| mmr.page_completed | one prepared page completed MMR batch output |
| mmr.skipped_missing_numbering_base | MMR could not process that page because its required base numbering artifact was absent |
| numbering.page_completed | one page completed final numbering work |
| page_skipped.user_excluded | caller/operator exclusion intentionally skipped that page in the reported stage |

Unknown detail codes are additive observations, not new terminal states.

### 2.2 Warnings and skipped pages

A public-safe warning that is useful while a job is running may be surfaced as a
`stage_progress` event with a stable namespaced `detail_code` and, where meaningful, a
`page_number`. The progress stream does not carry arbitrary diagnostic text, internal paths, or
stack traces.

Terminal warning retention remains the responsibility of `JobResult.warnings`, whose stable
`code` / caller-safe `message` contract is defined by `ENGINE_JOB_CONTRACT.md`. A progress
detail is therefore an observation, not a substitute for the terminal result.

Skipped-page details follow the same rule. A skip such as `page_skipped.user_excluded` does not by
itself imply failure, review-required, or success; the terminal state is determined by the same
lifecycle/result disposition used for the job.

## 3. Ordering and terminal semantics

The v1 ordering rules remain unchanged:

- one stream contains one job_id;
- sequence is strictly increasing;
- no event follows a terminal event;
- terminal progress kinds are derived from the terminal JobStatus.

TelemetryRecorder.terminal() maps exactly:

| JobStatus | ProgressKind |
| --- | --- |
| succeeded | job_succeeded |
| review_required | job_review_required |
| failed | job_failed |
| cancelled | job_cancelled |

Deadline and explicit-cancellation interpretation remains owned by
ENGINE_JOB_LIFECYCLE.md; telemetry must not redefine it.

When called directly and owning its recorder, the config-first run_pipeline() reports a normal
return as job_succeeded and an unhandled ordinary exception as job_failed, without constructing
an EngineError or inferring review_required. The current PipelineJobExecutor instead supplies
its own telemetry_recorder and owns terminal emission after artifact publication/cleanup, using
the same succeeded/failed disposition as its JobResult. It does not currently produce
review_required or cancelled results; those remain supported v1 recorder/contract values.

## 4. Progress units

Per-page progress is reported only where the current execution boundary can state it truthfully.

`page_number` is a one-based ordinal within the work set reported by that stage. It is not a
promise that the source PDF page index is contiguous. Once the config-first runner has collected its
ordered pipeline page set, downstream construction/MMR/numbering stages use the same page ordinal.

Preprocessing can legitimately have a different work set. For example, the current config-first
runner applies `page_limit` after PDF rendering, so `pdf_render` may report more prepared pages
than later stages process. Callers must therefore use each event's `stage_id`,
`completed_units`, and `total_units` together rather than treating a page ordinal as a global
cross-stage source-page identifier.

When completed_units / total_units are present:

- both are integers;
- completed_units <= total_units;
- unit identifies the work unit, currently usually page.

Callers may display completed_units / total_units, but must not assume equal work per page. In
particular, dense source generation and model work can be phase-batched and page costs vary
substantially. The engine must not emit a fabricated smooth percentage merely to make a UI look
active.

The current dense detection boundary is therefore reported as a coarse score_detection span rather
than pretending the internal all-pages SR / page-local worker graph is a uniform page counter.

Within that span, `detection.source_page_completed` is a `stage_progress` event for one sub-unit:
per-page detector source generation. `completed_units` / `total_units` (unit `page`) count the page
results the engine has collected and verified, and `page_number` is that count's latest ordinal.
They are not a completion fraction of `score_detection`: when the two counts are equal, hybrid
consensus, dense candidate reconstruction and CNN scoring still follow. Results are collected in
input order, so with several workers a later page that finished first is reported only after the
earlier ones. A failed or cancelled page is never counted, and a dry run emits no such event.
The preceding SR batch (until `detection.sr_completed`), the work before the first page result, and
the work after the last page result have no intermediate notifications.

## 5. Timing semantics

elapsed_ms uses a monotonic wall clock around coarse engine spans.

It is intentionally **not** CUDA-kernel timing:

- public telemetry does not call torch.cuda.synchronize();
- it does not insert CUDA events;
- it does not reinterpret asynchronous GPU execution as a profiler-grade model inference duration.

This keeps structured progress lightweight and avoids changing GPU scheduling merely to obtain
telemetry. Detailed synchronization-correct attribution remains developer profiling work such as the
historical #281 methodology.

A stage that exits by exception is retained in the compact summary as state = aborted and does not
emit a false stage_completed event. The job may then emit its appropriate terminal failure or
cancellation event.

## 6. Resource summary

Resource sampling is **opt-in**. It is disabled for ordinary production/config-first execution.

When enabled, ResourceSampler performs best-effort periodic sampling without CUDA synchronization:

- recursive process-tree RSS and CPU use via psutil when available;
- process-tree GPU memory by matching sampled process PIDs to nvidia-smi compute-app accounting;
- device-level GPU utilization from nvidia-smi.

The compact numeric projection uses fields compatible with JobResult.resources:

- wall_time_seconds;
- progress_sink_error_count;
- resource_sample_count;
- resource_sample_interval_seconds;
- peak_process_tree_rss_bytes when process-tree measurement is available;
- peak_process_tree_cpu_percent when process-tree measurement is available;
- peak_process_count when process-tree measurement is available;
- peak_gpu_memory_bytes when NVIDIA process accounting is available;
- peak_device_gpu_utilization_percent when NVIDIA device sampling is available.

All are finite, non-negative numeric values as required by v1 JobResult.resources.

Sampling is observational rather than a hard quota mechanism. Periodic sampling can miss short
spikes, and device utilization can include unrelated work on a shared GPU. Hard CPU/RAM/GPU/disk
limits remain worker/container responsibilities under ENGINE_INPUT_SAFETY.md and
ENGINE_JOB_LIFECYCLE.md.

The implementation deliberately keeps psutil optional. Absence of an optional measurement source
omits those peak fields rather than failing the engine job.

## 7. Compact summary

TelemetryRecorder.summary() produces:

- schema pdfscorebar.engine.telemetry_summary.v1;
- job_id;
- coarse stage_spans containing stable stage IDs, elapsed milliseconds, and
  completed / aborted state;
- a numeric resources object.

The summary does not contain internal run-directory paths, model paths, subprocess command lines, or
raw logs. The current PipelineJobExecutor copies the numeric resource projection into
JobResult.resources and retains the fuller summary as a debug artifact for the debug profile.

Progress sink failures are isolated from score processing and counted in
progress_sink_error_count. A failed observer must not silently turn otherwise valid score
processing into a different detector/MMR result.

## 8. Current config-first integration

src.pipeline.main.run_pipeline() now accepts optional:

- on_progress;
- telemetry_summary_path;
- sample_resources;
- resource_sample_interval_seconds;
- telemetry_recorder (an executor-owned recorder).

When none are requested, no TelemetryRecorder is constructed and the existing pipeline execution
path remains the default. An executor-owned telemetry_recorder is mutually exclusive with
on_progress, telemetry_summary_path, and sample_resources; in that mode the executor owns
terminal emission, recorder closure, and summary retention.

The repository-local CLI exposes corresponding opt-in flags:

~~~bash
python -m src.pipeline.main \
  --config configs/dense_full_pipeline.yaml \
  --progress-jsonl artifacts/progress.jsonl \
  --telemetry-summary artifacts/telemetry.json
~~~

Resource sampling is separately enabled:

~~~bash
python -m src.pipeline.main \
  --config configs/dense_full_pipeline.yaml \
  --progress-jsonl artifacts/progress.jsonl \
  --telemetry-summary artifacts/telemetry.json \
  --sample-resources
~~~

When resource sampling is enabled without an explicit telemetry summary path, the config-first
runner retains the compact summary as `telemetry.json` inside that run directory instead of
discarding the sampled values.

JSONL progress is machine-readable and independent of console/file log wording. Diagnostic
pipeline.log remains useful for developers but is not a caller state contract.

## 9. Validation and non-impact contract

Focused tests cover:

- additive ProgressEvent serialization;
- strict sequence/terminal behavior;
- exact JobStatus -> terminal ProgressKind mapping;
- no event after terminal;
- aborted-stage behavior;
- progress sink failure isolation;
- JobResult.resources compatibility;
- current run_pipeline() default-off behavior;
- current config-runner success/failure terminal emission.

The telemetry integration does not change model/runtime selection, detector thresholds, image
geometry, grouping/MMR/numbering rules, or artifact publication rules. Default execution does not
construct the recorder. Opt-in coarse timing uses only monotonic host timing; optional resource
sampling uses observational host/NVIDIA queries and does not synchronize GPU work.

Because the current implementation touches the pipeline/orchestrator surface, repository validation
policy still requires the applicable pipeline smoke check even though telemetry is default-off.
That smoke validates wiring/runtime compatibility; it is distinct from claiming a numerical
accuracy change.

A detector/full68 accuracy rerun is not a causal requirement for this observer-only contract change
because candidate generation, routing, numerical behavior, and output semantics are unchanged.
If later work moves telemetry inside numerically sensitive GPU kernels, changes process/model
lifetime or scheduling, or changes outputs, validation must be reclassified under
`docs/dev/VALIDATION_POLICY.md`.

## 10. Local browser progress projection (#561)

`ProgressEstimate` consumes v1 events and a caller-supplied plan. The launcher groups the two
artifact materialization spans and appends local publication after successful engine termination.
The observed `detection.sr_completed` boundary splits detection timing without adding a numbered
step. Unexpected stage order keeps the observed stage visible and makes the plan and estimate
unavailable. Saved `result.json` remains authoritative for terminal status.

The launcher measures monotonic wall time from worker entry to verified publication. It retains
up to 50 successful full timings in a local JSON file in the results directory. The file contains
a runtime identity, a configuration digest, a local input digest for deduplication, selected page
count, render pixel counts, the first complete success of each session flag, and phase durations.
The runtime identity requires the distribution build identity and one observable NVIDIA GPU and
driver. If incompatible, unreadable, or unwritable, the history is optional and results are
published normally. History is never returned in the jobs API.

The three closest distinct scores excluding the current input are selected by the largest ratio
across page count, average pixels per page and maximum page pixels. Each ratio is limited to 1.5.
Observed durations are used directly. If detection preparation remains, the reference set needs
both a first-in-session and subsequent sample. Once the engine confirms the SR batch has
finished, the forecast can use remaining detection time and subsequent phases independently of
the preparation time. The application does not infer a GPU cache hit from a session number.

Each reference supplies its remaining time, subtracting elapsed time from the present phase and
including the later phases. The displayed range uses the minimum and maximum with half of
their observed spread added to each end. Forecasts are withheld when the phase outlasts the
observed phase maximum plus half its spread, or when the range width exceeds the greater of
60 seconds and half the median remaining time. Overall progress uses actual time in completed
phases divided by that time plus median predicted work for the unfinished phases, capped at 99%.
Only phase transitions advance the fraction. The queue head can use the running job's range as
its estimated time to start. Time since the last engine notification measures event receipt.

While the latest event is `detection.source_page_completed`, `activity` carries
`detection_source_pages: true`, which scopes the `progress` page counts to per-page source
generation. The browser labels them accordingly. These events do not split a timing phase or change
the forecast or the timing history; they only restart the time since the last engine notification.

`GET /api/jobs` returns `activity` for running jobs with the stage ID, position, remaining
stages and timing fields. `remaining_seconds` and the queued job's `start_remaining_seconds`
are pairs of lower and upper bounds in seconds, or null. The browser rounds the bounds out to
whole minutes and uses its own translated labels. Correction requests use the existing review
service and its locking rules.
