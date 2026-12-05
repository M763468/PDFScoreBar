import pytest

from src.pipeline.engine_contract import (
    ContractValidationError,
    JobResult,
    JobStatus,
    ProgressEvent,
    ProgressKind,
    validate_progress_sequence,
)
from src.pipeline.engine_telemetry import (
    SCORE_DETECTION_AFTER_SR,
    SOURCE_PAGE_COMPLETED_DETAIL_CODE,
    SR_COMPLETED_DETAIL_CODE,
    TELEMETRY_SUMMARY_SCHEMA,
    ProgressEstimate,
    ResourceSampler,
    TelemetryRecorder,
)


def _provenance() -> dict[str, str]:
    return {
        "engine_version": "0.1.0",
        "pipeline_version": "dense-v1",
        "source_commit": "abc123",
    }


def test_progress_event_telemetry_fields_round_trip_deterministically():
    event = ProgressEvent(
        job_id="job-1",
        sequence=3,
        kind=ProgressKind.STAGE_COMPLETED,
        stage_id="score_detection",
        completed_units=2,
        total_units=2,
        unit="page",
        elapsed_ms=1250,
        detail_code="detection.completed",
    )

    restored = ProgressEvent.from_json(event.to_json())

    assert restored == event
    assert restored.to_dict()["elapsed_ms"] == 1250
    assert restored.to_dict()["detail_code"] == "detection.completed"


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (JobStatus.SUCCEEDED, ProgressKind.JOB_SUCCEEDED),
        (JobStatus.REVIEW_REQUIRED, ProgressKind.JOB_REVIEW_REQUIRED),
        (JobStatus.FAILED, ProgressKind.JOB_FAILED),
        (JobStatus.CANCELLED, ProgressKind.JOB_CANCELLED),
    ],
)
def test_recorder_terminal_kind_matches_job_status(status, kind):
    events = []
    recorder = TelemetryRecorder("job-1", on_progress=events.append)

    recorder.start_job()
    with recorder.stage("score_detection", completed_units=1, total_units=1, unit="page"):
        recorder.progress(
            "score_detection",
            page_number=1,
            completed_units=1,
            total_units=1,
            unit="page",
        )
    terminal = recorder.terminal(status)

    validate_progress_sequence(events)
    assert terminal.kind is kind
    assert terminal.terminal is True
    assert events[-1] == terminal
    assert events[0].kind is ProgressKind.JOB_STARTED
    assert any(event.elapsed_ms is not None for event in events)


def test_recorder_rejects_events_after_terminal():
    recorder = TelemetryRecorder("job-1")
    recorder.start_job()
    recorder.terminal(JobStatus.SUCCEEDED)

    with pytest.raises(RuntimeError, match="after terminal"):
        recorder.progress("numbering")


def test_progress_sink_failure_is_isolated_from_engine_execution():
    attempts = []

    def broken_sink(event: ProgressEvent) -> None:
        attempts.append(event.sequence)
        raise RuntimeError("sink unavailable")

    recorder = TelemetryRecorder("job-1", on_progress=broken_sink)

    recorder.start_job()
    with recorder.stage("numbering"):
        pass
    recorder.terminal(JobStatus.SUCCEEDED)

    assert attempts == [0, 1, 2, 3]
    assert recorder.job_resources()["progress_sink_error_count"] == 4


def test_aborted_stage_is_retained_without_false_stage_completed_event():
    events = []
    recorder = TelemetryRecorder("job-1", on_progress=events.append)
    recorder.start_job()

    with pytest.raises(ValueError, match="boom"):
        with recorder.stage("measure_construction"):
            raise ValueError("boom")

    recorder.terminal(JobStatus.FAILED)
    summary = recorder.summary()

    assert [event.kind for event in events] == [
        ProgressKind.JOB_STARTED,
        ProgressKind.STAGE_STARTED,
        ProgressKind.JOB_FAILED,
    ]
    assert summary["stage_spans"][0]["state"] == "aborted"


def test_summary_resources_are_job_result_compatible_without_sampling():
    recorder = TelemetryRecorder("job-1")
    recorder.start_job()
    with recorder.stage("artifact_materialization"):
        pass
    recorder.terminal(JobStatus.SUCCEEDED)

    summary = recorder.summary()
    result = JobResult(
        job_id="job-1",
        status=JobStatus.SUCCEEDED,
        provenance=_provenance(),
        pages={"requested": 1, "processed": 1, "skipped": 0},
        resources=recorder.job_resources(),
    )

    assert summary["schema"] == TELEMETRY_SUMMARY_SCHEMA
    assert summary["job_id"] == "job-1"
    assert summary["stage_spans"][0]["stage_id"] == "artifact_materialization"
    assert result.resources["wall_time_seconds"] >= 0
    assert result.resources["progress_sink_error_count"] == 0


def test_stage_auto_starts_job_stream():
    events = []
    recorder = TelemetryRecorder("job-1", on_progress=events.append)

    with recorder.stage("input_validation"):
        pass
    recorder.terminal(JobStatus.SUCCEEDED)

    assert events[0].kind is ProgressKind.JOB_STARTED
    validate_progress_sequence(events)


@pytest.mark.parametrize(
    "interval_seconds",
    [0.0, -1.0, float("nan"), float("inf"), float("-inf")],
)
def test_resource_sampler_rejects_non_finite_or_non_positive_interval(interval_seconds):
    with pytest.raises(ValueError, match="finite and positive"):
        ResourceSampler(interval_seconds=interval_seconds)


def test_gpu_process_memory_query_filters_to_process_tree(monkeypatch):
    def fake_check_output(command, **kwargs):
        assert "--query-compute-apps=pid,used_gpu_memory" in command
        return "100, 256\n200, 128\n"

    monkeypatch.setattr("src.pipeline.engine_telemetry.subprocess.check_output", fake_check_output)

    memory_bytes, seen = ResourceSampler._query_gpu_process_memory({100})

    assert seen is True
    assert memory_bytes == 256 * 1024 * 1024


def test_gpu_utilization_query_uses_peak_visible_device(monkeypatch):
    def fake_check_output(command, **kwargs):
        assert "--query-gpu=utilization.gpu" in command
        return "10\n87\n"

    monkeypatch.setattr("src.pipeline.engine_telemetry.subprocess.check_output", fake_check_output)

    utilization, seen = ResourceSampler._query_device_gpu_utilization()

    assert seen is True
    assert utilization == 87.0


def test_resource_summary_omits_gpu_memory_when_only_utilization_is_measurable(monkeypatch):
    sampler = ResourceSampler()
    monkeypatch.setattr(
        sampler,
        "_sample_process_tree",
        lambda sample_time: ({100}, 0, None),
    )
    monkeypatch.setattr(
        sampler,
        "_query_gpu_process_memory",
        lambda process_ids: (0, False),
    )
    monkeypatch.setattr(
        sampler,
        "_query_device_gpu_utilization",
        lambda: (42.0, True),
    )

    sampler._sample_once()
    summary = sampler.summary()

    assert "peak_gpu_memory_bytes" not in summary
    assert summary["peak_device_gpu_utilization_percent"] == 42.0


def test_resource_summary_omits_gpu_utilization_when_only_memory_is_measurable(monkeypatch):
    sampler = ResourceSampler()
    monkeypatch.setattr(
        sampler,
        "_sample_process_tree",
        lambda sample_time: ({100}, 0, None),
    )
    monkeypatch.setattr(
        sampler,
        "_query_gpu_process_memory",
        lambda process_ids: (256 * 1024 * 1024, True),
    )
    monkeypatch.setattr(
        sampler,
        "_query_device_gpu_utilization",
        lambda: (0.0, False),
    )

    sampler._sample_once()
    summary = sampler.summary()

    assert summary["peak_gpu_memory_bytes"] == 256 * 1024 * 1024
    assert "peak_device_gpu_utilization_percent" not in summary


@pytest.mark.parametrize(
    "kwargs",
    [
        {"elapsed_ms": -1},
        {"detail_code": ""},
    ],
)
def test_progress_event_rejects_invalid_additive_telemetry_fields(kwargs):
    with pytest.raises(ContractValidationError):
        ProgressEvent(
            job_id="job-1",
            sequence=0,
            kind=ProgressKind.STAGE_PROGRESS,
            stage_id="numbering",
            **kwargs,
        )


def test_progress_estimate_uses_measured_weights_without_advancing_silent_stage():
    estimate = ProgressEstimate(("job", "score_detection", "numbering"), 100)
    estimate.set_references(((10, 90, 10), (10, 95, 10), (10, 100, 10)), includes_startup=True)
    estimate.observe(ProgressEvent("job-1", 0, "job_started", "job"), 101)
    estimate.observe(ProgressEvent("job-1", 1, "stage_started", "score_detection"), 110)
    assert estimate.snapshot(120) == {
        "stage_id": "score_detection",
        "stage_number": 2,
        "stage_count": 3,
        "remaining_stages": ["numbering"],
        "elapsed_seconds": 20,
        "last_event_seconds": 10,
        "overall_fraction": pytest.approx(10 / 115),
        "remaining_seconds": [85, 105],
    }
    quiet = estimate.snapshot(205)
    assert quiet["last_event_seconds"] == 95
    assert quiet["overall_fraction"] == pytest.approx(10 / 115)
    assert quiet["remaining_seconds"] == [7, 18]
    assert estimate.snapshot(301)["overall_fraction"] is None
    estimate.observe(ProgressEvent("job-1", 2, "stage_completed", "score_detection"), 302)
    estimate.observe(ProgressEvent("job-1", 3, "stage_started", "numbering"), 303)
    assert estimate.snapshot(304)["remaining_seconds"] == [9, 9]
    assert estimate.measured(313) == (10, 193, 10)


@pytest.mark.parametrize(
    ("samples", "startup"),
    [
        ((), True),
        (((4, 30, 2),) * 2, True),
        (((4, 30, 2), (4, 30, 2), (4, 120, 2)), True),
        (((4, 30, 2),) * 3, False),
    ],
)
def test_progress_estimate_withholds_missing_or_inconsistent_reference(samples, startup):
    estimate = ProgressEstimate(("job", "score_detection", "numbering"), 0)
    estimate.set_references(samples, includes_startup=startup)
    assert estimate.snapshot(1)["overall_fraction"] is None
    assert estimate.snapshot(1)["remaining_seconds"] is None
    estimate.enter("score_detection", 2)
    estimate.enter("numbering", 100)
    if len(samples) >= 3:
        assert estimate.snapshot(101)["remaining_seconds"] == [1, 1]


def test_progress_estimate_tolerates_duplicate_artifact_span_and_unknown_route():
    estimate = ProgressEstimate(("job", "artifact_materialization"), 0)
    for sequence, kind in enumerate(("stage_started", "stage_completed", "stage_started")):
        estimate.observe(
            ProgressEvent("job-1", sequence, kind, "artifact_materialization"), sequence + 1
        )
    assert estimate.snapshot(4)["stage_number"] == 2
    assert estimate.measured(5) == (1, 4)

    estimate.observe(ProgressEvent("job-1", 3, "stage_started", "correction_application"), 4)
    assert estimate.snapshot(5)["stage_id"] == "correction_application"
    assert estimate.snapshot(5)["stage_number"] is None
    assert estimate.snapshot(5)["remaining_stages"] is None
    assert estimate.measured(5) is None


def test_progress_estimate_withdraws_forecast_on_terminal_failure():
    estimate = ProgressEstimate(("job", "score_detection"), 0)
    estimate.set_references(((10, 90),) * 3, includes_startup=True)
    estimate.observe(ProgressEvent("job-1", 0, "stage_started", "score_detection"), 10)
    assert estimate.snapshot(20)["remaining_seconds"] == [80, 80]
    estimate.observe(ProgressEvent("job-1", 1, "job_failed", "job"), 21)
    assert estimate.snapshot(21)["remaining_seconds"] is None
    assert estimate.snapshot(21)["overall_fraction"] is None


def test_sr_completion_recovers_forecast_without_claiming_cache_hit_or_extra_stage():
    estimate = ProgressEstimate(
        ("job", "score_detection", SCORE_DETECTION_AFTER_SR, "numbering"), 0
    )
    estimate.set_references(
        ((1, 30, 60, 10), (1, 90, 62, 8), (1, 60, 61, 9)), includes_startup=False
    )
    estimate.observe(ProgressEvent("job", 0, "stage_started", "score_detection"), 1)
    assert estimate.snapshot(2)["remaining_seconds"] is None
    estimate.observe(
        ProgressEvent(
            "job", 1, "stage_progress", "score_detection", detail_code=SR_COMPLETED_DETAIL_CODE
        ),
        45,
    )
    view = estimate.snapshot(45)
    assert view["detection_images_ready"] is True
    assert view["stage_id"] == "score_detection"
    assert view["stage_number"] == 2
    assert view["stage_count"] == 3
    assert view["remaining_seconds"] == [70, 70]
    estimate.observe(ProgressEvent("job", 2, "stage_completed", "score_detection"), 105)
    estimate.observe(ProgressEvent("job", 3, "stage_started", "numbering"), 105)
    assert estimate.snapshot(105)["stage_number"] == 3
    assert estimate.measured(115) == (1, 44, 60, 10)


def test_progress_estimate_ignores_references_for_a_different_plan():
    estimate = ProgressEstimate(("job", "score_detection", "numbering"), 0)
    estimate.set_references(((1, 2),) * 3, includes_startup=True)
    estimate.observe(ProgressEvent("job-1", 0, "stage_started", "score_detection"), 1)
    view = estimate.snapshot(2)
    assert view["remaining_seconds"] is None
    assert view["overall_fraction"] is None


def test_progress_estimate_never_reports_negative_times():
    estimate = ProgressEstimate(("job", "numbering"), 10)
    estimate.observe(ProgressEvent("job-1", 0, "job_started", "job"), 12)
    view = estimate.snapshot(5)
    assert view["elapsed_seconds"] == 0
    assert view["last_event_seconds"] == 0


def test_source_page_progress_scopes_counts_without_moving_phase_or_forecast():
    def event(sequence, kind="stage_progress", stage="score_detection", completed=None):
        extra = (
            {
                "completed_units": completed,
                "total_units": 19,
                "unit": "page",
                "detail_code": SOURCE_PAGE_COMPLETED_DETAIL_CODE,
            }
            if completed
            else {}
        )
        return ProgressEvent("job", sequence, kind, stage, **extra)

    plan = ("job", "score_detection", SCORE_DETECTION_AFTER_SR, "numbering")
    samples = ((1, 30, 60, 10), (1, 90, 62, 8), (1, 60, 61, 9))
    observed, silent = ProgressEstimate(plan, 0), ProgressEstimate(plan, 0)
    for estimate in (observed, silent):
        estimate.set_references(samples, includes_startup=False)
        estimate.observe(event(0, "stage_started"), 1)
        estimate.observe(
            ProgressEvent(
                "job", 1, "stage_progress", "score_detection", detail_code=SR_COMPLETED_DETAIL_CODE
            ),
            45,
        )
    observed.observe(event(2, completed=2), 50)
    observed.observe(event(2, completed=19), 51)  # duplicate sequence
    observed.observe(event(1, completed=1), 51)  # out of order
    assert observed.event.completed_units == 2
    view, baseline = observed.snapshot(55), silent.snapshot(55)
    assert view.pop("detection_source_pages") is True
    assert view.pop("last_event_seconds") == 5
    assert baseline.pop("last_event_seconds") == 10
    assert view == baseline
    assert view["remaining_seconds"] is not None
    assert observed.starts == silent.starts

    observed.observe(event(3, "stage_completed"), 105)
    assert "detection_source_pages" not in observed.snapshot(105)
    observed.observe(event(4, "stage_started", "numbering"), 105)
    silent.observe(event(2, "stage_started", "numbering"), 105)
    assert observed.measured(115) == silent.measured(115)

    failed = ProgressEstimate(plan, 0)
    failed.observe(event(0, completed=2), 1)
    failed.observe(event(1, "job_failed", "job"), 2)
    failed.observe(event(2, completed=3), 3)  # after terminal
    assert "detection_source_pages" not in failed.snapshot(3)
