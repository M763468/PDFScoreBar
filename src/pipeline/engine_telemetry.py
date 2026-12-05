"""Structured progress and optional resource telemetry for one engine job."""

from __future__ import annotations

import logging
import math
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from itertools import pairwise
from statistics import median
from typing import Any, Iterator

from src.pipeline.engine_contract import (
    JobStatus,
    ProgressCallback,
    ProgressEvent,
    ProgressKind,
)

logger = logging.getLogger(__name__)

SR_COMPLETED_DETAIL_CODE = "detection.sr_completed"
SOURCE_PAGE_COMPLETED_DETAIL_CODE = "detection.source_page_completed"
SCORE_DETECTION_AFTER_SR = "score_detection_after_sr"

TELEMETRY_SUMMARY_SCHEMA = "pdfscorebar.engine.telemetry_summary.v1"

_TERMINAL_KIND_BY_STATUS = {
    JobStatus.SUCCEEDED: ProgressKind.JOB_SUCCEEDED,
    JobStatus.REVIEW_REQUIRED: ProgressKind.JOB_REVIEW_REQUIRED,
    JobStatus.FAILED: ProgressKind.JOB_FAILED,
    JobStatus.CANCELLED: ProgressKind.JOB_CANCELLED,
}


class ResourceSampler:
    """Best-effort opt-in process-tree/resource sampler.

    The sampler deliberately does not synchronize CUDA. Process-tree RSS/CPU
    uses psutil when it is available. GPU memory is attributed to PIDs in the
    sampled process tree through nvidia-smi compute-app accounting.
    """

    def __init__(self, *, interval_seconds: float = 1.0) -> None:
        interval_seconds = float(interval_seconds)
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("resource sample interval must be finite and positive")
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False
        self._previous_sample_time: float | None = None
        self._previous_cpu_seconds: float | None = None
        self._sample_count = 0
        self._psutil_available: bool | None = None
        self._gpu_memory_seen = False
        self._gpu_utilization_seen = False
        self._peak_process_tree_rss_bytes = 0
        self._peak_process_tree_cpu_percent = 0.0
        self._peak_process_count = 0
        self._peak_gpu_memory_bytes = 0
        self._peak_device_gpu_utilization_percent = 0.0

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread.start()

    def stop(self) -> None:
        if not self._started:
            return
        self._stop.set()
        self._thread.join()

    def _sample_process_tree(self, sample_time: float) -> tuple[set[int], int, float | None]:
        process_ids = {os.getpid()}
        try:
            import psutil  # type: ignore[import-not-found]
        except Exception:
            self._psutil_available = False
            return process_ids, 0, None

        self._psutil_available = True
        try:
            root = psutil.Process(os.getpid())
            processes = [root]
            try:
                processes.extend(root.children(recursive=True))
            except psutil.Error:
                pass
        except psutil.Error:
            return process_ids, 0, None

        rss_bytes = 0
        cpu_seconds = 0.0
        alive_ids: set[int] = set()
        for process in processes:
            try:
                memory = process.memory_info()
                cpu_times = process.cpu_times()
            except psutil.Error:
                continue
            alive_ids.add(int(process.pid))
            rss_bytes += int(memory.rss)
            cpu_seconds += float(cpu_times.user) + float(cpu_times.system)

        cpu_percent = None
        if self._previous_sample_time is not None and self._previous_cpu_seconds is not None:
            elapsed = max(sample_time - self._previous_sample_time, 1e-9)
            cpu_delta = max(cpu_seconds - self._previous_cpu_seconds, 0.0)
            cpu_percent = (cpu_delta / elapsed) * 100.0

        self._previous_sample_time = sample_time
        self._previous_cpu_seconds = cpu_seconds
        return alive_ids or process_ids, rss_bytes, cpu_percent

    @staticmethod
    def _query_gpu_process_memory(process_ids: set[int]) -> tuple[int, bool]:
        try:
            output = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-compute-apps=pid,used_gpu_memory",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return 0, False

        memory_mib = 0
        for line in output.splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) != 2:
                continue
            try:
                pid = int(parts[0])
                used_mib = int(parts[1])
            except ValueError:
                continue
            if pid in process_ids:
                memory_mib += max(used_mib, 0)
        return memory_mib * 1024 * 1024, True

    @staticmethod
    def _query_device_gpu_utilization() -> tuple[float, bool]:
        try:
            output = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return 0.0, False

        values: list[float] = []
        for line in output.splitlines():
            try:
                values.append(float(line.strip()))
            except ValueError:
                continue
        return (max(values) if values else 0.0), bool(values)

    def _sample_once(self) -> None:
        sample_time = time.perf_counter()
        process_ids, rss_bytes, cpu_percent = self._sample_process_tree(sample_time)
        gpu_memory_bytes, gpu_memory_seen = self._query_gpu_process_memory(process_ids)
        gpu_utilization, gpu_utilization_seen = self._query_device_gpu_utilization()

        self._sample_count += 1
        self._peak_process_count = max(self._peak_process_count, len(process_ids))
        self._peak_process_tree_rss_bytes = max(self._peak_process_tree_rss_bytes, rss_bytes)
        if cpu_percent is not None:
            self._peak_process_tree_cpu_percent = max(
                self._peak_process_tree_cpu_percent,
                cpu_percent,
            )
        self._peak_gpu_memory_bytes = max(self._peak_gpu_memory_bytes, gpu_memory_bytes)
        self._peak_device_gpu_utilization_percent = max(
            self._peak_device_gpu_utilization_percent,
            gpu_utilization,
        )
        self._gpu_memory_seen = self._gpu_memory_seen or gpu_memory_seen
        self._gpu_utilization_seen = self._gpu_utilization_seen or gpu_utilization_seen

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self.interval_seconds)

    def summary(self) -> dict[str, float | int]:
        """Return only numeric fields suitable for JobResult.resources."""

        result: dict[str, float | int] = {
            "resource_sample_count": self._sample_count,
            "resource_sample_interval_seconds": self.interval_seconds,
        }
        if self._psutil_available:
            result.update(
                {
                    "peak_process_tree_rss_bytes": self._peak_process_tree_rss_bytes,
                    "peak_process_tree_cpu_percent": self._peak_process_tree_cpu_percent,
                    "peak_process_count": self._peak_process_count,
                }
            )
        if self._gpu_memory_seen:
            result["peak_gpu_memory_bytes"] = self._peak_gpu_memory_bytes
        if self._gpu_utilization_seen:
            result["peak_device_gpu_utilization_percent"] = (
                self._peak_device_gpu_utilization_percent
            )
        return result


class TelemetryRecorder:
    """Emit stable ProgressEvent records and retain compact stage/resource summary."""

    def __init__(
        self,
        job_id: str,
        *,
        on_progress: ProgressCallback | None = None,
        sample_resources: bool = False,
        resource_sample_interval_seconds: float = 1.0,
    ) -> None:
        if not job_id or not job_id.strip():
            raise ValueError("job_id must be a non-empty string")
        self.job_id = job_id
        self.on_progress = on_progress
        self._sequence = 0
        self._terminal_emitted = False
        self._started = False
        self._closed = False
        self._start_ns: int | None = None
        self._finished_ns: int | None = None
        self._stage_spans: list[dict[str, Any]] = []
        self._sink_error_count = 0
        self._resource_sampler = (
            ResourceSampler(interval_seconds=resource_sample_interval_seconds)
            if sample_resources
            else None
        )

    @property
    def active(self) -> bool:
        return self.on_progress is not None or self._resource_sampler is not None

    def start_job(self) -> ProgressEvent | None:
        if self._started:
            return None
        self._started = True
        self._start_ns = time.perf_counter_ns()
        if self._resource_sampler is not None:
            self._resource_sampler.start()
        return self.emit(ProgressKind.JOB_STARTED, "job")

    def _dispatch(self, event: ProgressEvent) -> None:
        if self.on_progress is None:
            return
        try:
            self.on_progress(event)
        except Exception:
            self._sink_error_count += 1
            logger.exception("Structured progress sink raised; continuing engine execution.")

    def emit(
        self,
        kind: ProgressKind,
        stage_id: str,
        *,
        page_number: int | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
        unit: str | None = None,
        elapsed_ms: int | None = None,
        detail_code: str | None = None,
    ) -> ProgressEvent:
        if self._terminal_emitted:
            raise RuntimeError("no telemetry events are allowed after terminal")
        event = ProgressEvent(
            job_id=self.job_id,
            sequence=self._sequence,
            kind=kind,
            stage_id=stage_id,
            page_number=page_number,
            completed_units=completed_units,
            total_units=total_units,
            unit=unit,
            elapsed_ms=elapsed_ms,
            detail_code=detail_code,
        )
        self._sequence += 1
        if event.terminal:
            self._terminal_emitted = True
        self._dispatch(event)
        return event

    def progress(
        self,
        stage_id: str,
        *,
        page_number: int | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
        unit: str | None = None,
        detail_code: str | None = None,
    ) -> ProgressEvent:
        if not self._started:
            self.start_job()
        return self.emit(
            ProgressKind.STAGE_PROGRESS,
            stage_id,
            page_number=page_number,
            completed_units=completed_units,
            total_units=total_units,
            unit=unit,
            detail_code=detail_code,
        )

    @contextmanager
    def stage(
        self,
        stage_id: str,
        *,
        completed_units: int | None = None,
        total_units: int | None = None,
        unit: str | None = None,
        detail_code: str | None = None,
    ) -> Iterator[None]:
        if not self._started:
            self.start_job()
        self.emit(
            ProgressKind.STAGE_STARTED,
            stage_id,
            completed_units=completed_units,
            total_units=total_units,
            unit=unit,
            detail_code=detail_code,
        )
        started_ns = time.perf_counter_ns()
        completed = False
        try:
            yield
            completed = True
        finally:
            elapsed_ms = max((time.perf_counter_ns() - started_ns) // 1_000_000, 0)
            span = {
                "stage_id": stage_id,
                "elapsed_ms": elapsed_ms,
                "state": "completed" if completed else "aborted",
            }
            if detail_code is not None:
                span["detail_code"] = detail_code
            self._stage_spans.append(span)
            if completed and not self._terminal_emitted:
                self.emit(
                    ProgressKind.STAGE_COMPLETED,
                    stage_id,
                    completed_units=completed_units,
                    total_units=total_units,
                    unit=unit,
                    elapsed_ms=elapsed_ms,
                    detail_code=detail_code,
                )

    def terminal(self, status: JobStatus) -> ProgressEvent:
        status = JobStatus(status)
        if not self._started:
            self.start_job()
        elapsed_ms = self.elapsed_ms
        event = self.emit(
            _TERMINAL_KIND_BY_STATUS[status],
            "job",
            elapsed_ms=elapsed_ms,
        )
        self.close()
        return event

    @property
    def elapsed_ms(self) -> int:
        if self._start_ns is None:
            return 0
        end_ns = self._finished_ns if self._finished_ns is not None else time.perf_counter_ns()
        return max((end_ns - self._start_ns) // 1_000_000, 0)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._finished_ns = time.perf_counter_ns()
        if self._resource_sampler is not None:
            self._resource_sampler.stop()

    def job_resources(self) -> dict[str, float | int]:
        resources: dict[str, float | int] = {
            "wall_time_seconds": self.elapsed_ms / 1000.0,
            "progress_sink_error_count": self._sink_error_count,
        }
        if self._resource_sampler is not None:
            resources.update(self._resource_sampler.summary())
        return resources

    def summary(self) -> dict[str, Any]:
        return {
            "schema": TELEMETRY_SUMMARY_SCHEMA,
            "job_id": self.job_id,
            "stage_spans": [dict(span) for span in self._stage_spans],
            "resources": self.job_resources(),
        }


# The default executor's PDF route. Both artifact spans belong to one step.
# Config-first callers with optional stages should supply their own plan.
PDF_JOB_STAGES = (
    "job",
    "input_validation",
    "pdf_render",
    "score_detection",
    "measure_construction",
    "measure_number_recognition",
    "numbering",
    "artifact_materialization",
)


class ProgressEstimate:
    """Project ordered telemetry onto a caller's plan and comparable measured runs.

    Times are monotonic seconds from the caller's clock. Boundaries use observed
    starts, so gaps between engine spans are included in the preceding step.
    Terminal disposition and any post-engine work belong to the caller.
    """

    def __init__(
        self,
        stages: tuple[str, ...],
        started: float,
    ) -> None:
        self.stages = stages
        self.visible_stages = tuple(dict.fromkeys(self._visible_stage(stage) for stage in stages))
        self.starts = [started]
        self.last_event: float | None = None
        self.event: ProgressEvent | None = None
        self.stage = stages[0]
        self.position: int | None = 0
        self.samples: tuple[tuple[float, ...], ...] = ()
        self.includes_startup = False

    def set_references(
        self, samples: tuple[tuple[float, ...], ...], *, includes_startup: bool
    ) -> None:
        self.samples = (
            samples
            if len(samples) >= 3 and all(len(sample) == len(self.stages) for sample in samples)
            else ()
        )
        self.includes_startup = includes_startup

    @staticmethod
    def _visible_stage(stage: str) -> str:
        return "score_detection" if stage == SCORE_DETECTION_AFTER_SR else stage

    def enter(self, stage: str, at: float) -> None:
        if stage == self.stage:
            return
        self.stage = stage
        if self.position is None:
            return
        next_position = self.position + 1
        if next_position == len(self.stages) or stage != self.stages[next_position]:
            self.position = None
            return
        self.position = next_position
        self.starts.append(at)

    def observe(self, event: ProgressEvent, at: float) -> None:
        if self.event is not None and (
            self.event.terminal or event.sequence <= self.event.sequence
        ):
            return
        self.event = event
        self.last_event = at
        if event.kind is ProgressKind.STAGE_STARTED:
            self.enter(event.stage_id, at)
        elif (
            event.kind is ProgressKind.STAGE_PROGRESS
            and event.stage_id == "score_detection"
            and event.detail_code == SR_COMPLETED_DETAIL_CODE
            and SCORE_DETECTION_AFTER_SR in self.stages
        ):
            self.enter(SCORE_DETECTION_AFTER_SR, at)
        elif not event.terminal and event.stage_id != self._visible_stage(self.stage):
            # A dropped start notification leaves the actual current stage visible.
            self.stage = event.stage_id
            self.position = None

    def measured(self, finished: float) -> tuple[float, ...] | None:
        if self.position != len(self.stages) - 1:
            return None
        return self._durations(finished)

    def _durations(self, at: float) -> tuple[float, ...]:
        return tuple(end - start for start, end in pairwise([*self.starts, at]))

    def _forecast(self, at: float, position: int) -> tuple[float | None, list[int] | None]:
        if not self.samples:
            return None, None
        if not self.includes_startup and "score_detection" in self.stages[position:]:
            return None, None

        current_age = at - self.starts[-1]
        current_times = [sample[position] for sample in self.samples]
        # Include half the observed spread on each side. Similar inputs
        # still vary in complexity and a cohort can be as small as three scores.
        if current_age > max(current_times) + (max(current_times) - min(current_times)) / 2:
            return None, None
        remaining = [
            max(0, sample[position] - current_age) + sum(sample[position + 1 :])
            for sample in self.samples
        ]
        spread = max(remaining) - min(remaining)
        lower = max(0.0, min(remaining) - spread / 2)
        upper = max(remaining) + spread / 2
        if upper <= 0 or upper - lower > max(60, median(remaining) / 2):
            return None, None

        completed = self.starts[-1] - self.starts[0]
        predicted_work = median(sum(sample[position:]) for sample in self.samples)
        fraction = min(0.99, completed / (completed + predicted_work)) if predicted_work else None
        # Completed time is actual, while unfinished time uses comparable
        # stage timings. Fractions change at a stage boundary, not on a timer.
        return fraction, [math.floor(lower), math.ceil(upper)]

    def snapshot(self, at: float) -> dict:
        position = self.position
        fraction = remaining = None
        stopped = self.event is not None and self.event.kind in {
            ProgressKind.JOB_FAILED,
            ProgressKind.JOB_CANCELLED,
        }
        if not stopped and position is not None:
            fraction, remaining = self._forecast(at, position)
        stage = self._visible_stage(self.stage)
        visible_position = self.visible_stages.index(stage) if position is not None else None
        return {
            "stage_id": stage,
            **({"detection_images_ready": True} if self.stage == SCORE_DETECTION_AFTER_SR else {}),
            # The latest page counts cover per-page source data, not the whole step.
            **(
                {"detection_source_pages": True}
                if self.event is not None
                and self.event.detail_code == SOURCE_PAGE_COMPLETED_DETAIL_CODE
                else {}
            ),
            "stage_number": visible_position + 1 if visible_position is not None else None,
            "stage_count": len(self.visible_stages) if visible_position is not None else None,
            "remaining_stages": (
                list(self.visible_stages[visible_position + 1 :])
                if visible_position is not None
                else None
            ),
            "elapsed_seconds": max(0, int(at - self.starts[0])),
            "last_event_seconds": (
                max(0, int(at - self.last_event)) if self.last_event is not None else None
            ),
            "overall_fraction": fraction,
            "remaining_seconds": remaining,
        }
