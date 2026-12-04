"""Local job storage and the runtime adapter used by the browser and launchers."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

from docker.distribution_job import _windows_job_id, run_local_job
from src.common.file_lock import lock_exclusive_nonblocking, open_lock_file
from src.pipeline.engine_contract import JobResult, JobStatus, ProgressKind
from src.pipeline.engine_executor import FAILURE_LOGS_NAME, FAILURE_RECORD_NAME
from src.pipeline.engine_input_safety import DEFAULT_JOB_SAFETY_POLICY
from src.pipeline.engine_telemetry import PDF_JOB_STAGES, SCORE_DETECTION_AFTER_SR, ProgressEstimate
from src.pipeline.review.final_output import _sanitize_output_name
from tools.browser_jobs.timing_history import (
    TimingHistory,
    TimingRecord,
    Workload,
    runtime_identity,
)
from tools.review_correction.history import atomic_bytes, encoded, now, package_path

JOB_ID = re.compile(r"job-[0-9a-f]{12,32}")
READY = {JobStatus.SUCCEEDED, JobStatus.REVIEW_REQUIRED}
MAX_BYTES = DEFAULT_JOB_SAFETY_POLICY.max_pdf_bytes
MAX_PAGES = DEFAULT_JOB_SAFETY_POLICY.max_selected_pages
DIAGNOSTICS = (FAILURE_RECORD_NAME, FAILURE_LOGS_NAME)
LOCAL_STAGES = (*PDF_JOB_STAGES, "local_publication")
_DETECTION = LOCAL_STAGES.index("score_detection") + 1
TIMING_STAGES = (*LOCAL_STAGES[:_DETECTION], SCORE_DETECTION_AFTER_SR, *LOCAL_STAGES[_DETECTION:])


@contextmanager
def exclusive_root(root: Path):
    """Keep one browser service per output root, including during shutdown."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # POSIX: O_NOFOLLOW + flock; Windows: link-refusing open + msvcrt lock (#535).
    fd = open_lock_file(root / ".browser-jobs.lock")
    with os.fdopen(fd, "rb") as lock:
        lock_exclusive_nonblocking(lock)
        yield


def new_job_id() -> str:
    """Browser job id; Windows uses the short id that keeps engine paths below MAX_PATH."""
    return _windows_job_id() if os.name == "nt" else f"job-{uuid4().hex}"


class Jobs:
    def __init__(self, root: Path, *, run_job=run_local_job):
        self.root = root.resolve()
        self.uploads = package_path(self.root, ".browser-jobs")
        self.uploads.mkdir(exist_ok=True, mode=0o700)
        self.run_job = run_job
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.active = {}
        self.timings = TimingHistory(self.uploads, runtime_identity(), len(TIMING_STAGES))
        self.first_success = True
        self.lock = Lock()

    def close(self):
        self.worker.shutdown()

    def submit(self, stream, size: int, name: str, pages: list[int]) -> str:
        with self.lock:
            if len(self.active) >= 2:
                raise OverflowError("Wait for a submitted job to finish")
            job_id = new_job_id()
            if (self.root / job_id).exists():
                raise FileExistsError(job_id)
            directory = self.uploads / job_id
            directory.mkdir(mode=0o700)
            self.active[job_id] = {"status": "uploading"}
        try:
            # Only the display name comes from the browser.
            pdf = directory / "score.pdf"
            with pdf.open("xb") as output:
                remaining = size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Incomplete PDF upload")
                    output.write(chunk)
                    remaining -= len(chunk)
            atomic_bytes(
                directory / "submission.json",
                encoded(
                    {
                        "filename": name,
                        "created_at": now(),
                        "selected_pages": pages,
                    }
                ),
            )
            output_name = _sanitize_output_name(name, is_path=True)
            with self.lock:
                # Insertion order now matches executor admission, even if uploads finish out of order.
                self.active.pop(job_id)
                self.active[job_id] = {"status": "queued", "queued_at": monotonic()}
                self.worker.submit(self._run, job_id, pdf, pages, output_name)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            with self.lock:
                self.active.pop(job_id, None)
            raise
        return job_id

    def _run(self, job_id: str, pdf: Path, pages: list[int], output_name: str | None = None):
        with self.lock:
            estimate = ProgressEstimate(TIMING_STAGES, monotonic())
            self.active[job_id] = {"status": "running", "estimate": estimate}

        def progress(event):
            if event.job_id != job_id:
                return
            with self.lock:
                at = monotonic()
                estimate.observe(event, at)
                if estimate.event is event and event.kind in {
                    ProgressKind.JOB_SUCCEEDED,
                    ProgressKind.JOB_REVIEW_REQUIRED,
                }:
                    estimate.enter("local_publication", at)

        workload = None
        record = None

        def validated_input(meta, config_hash):
            nonlocal workload
            workload = Workload.validated(meta, config_hash)
            samples, includes_startup = self.timings.references(workload)
            with self.lock:
                estimate.set_references(samples, includes_startup=includes_startup)

        try:
            run_kwargs = {
                "job_id_factory": lambda: job_id,
                "on_progress": progress,
                **({"on_input_validated": validated_input} if self.timings.runtime else {}),
            }
            if output_name is not None:
                params = inspect.signature(self.run_job).parameters
                if "output_name" in params or any(
                    param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
                ):
                    run_kwargs["output_name"] = output_name
            self.run_job(
                pdf,
                self.root,
                pages,
                **run_kwargs,
            )
            result = self.result(job_id)
            if result.status in READY and workload is not None:
                with self.lock:
                    sample = estimate.measured(monotonic())
                    if sample is not None:
                        record = TimingRecord(workload, self.first_success, sample)
                        self.first_success = False
        except Exception:
            logging.exception("Local job %s failed before result publication", job_id)
            try:
                atomic_bytes(pdf.with_name("failed"), b"")
            except OSError:
                logging.exception("Could not record failure for %s", job_id)
        finally:
            with self.lock:
                self.active.pop(job_id, None)
        if record is not None:
            self.timings.add(record)

    def _active_snapshot(self):
        with self.lock:
            at = monotonic()
            active = {}
            queued = 0
            time_until_start = None
            for job_id, job in self.active.items():
                if job["status"] == "running":
                    estimate = job["estimate"]
                    view = estimate.snapshot(at)
                    active[job_id] = {"status": "running", "activity": view}
                    time_until_start = view["remaining_seconds"]
                    event = estimate.event
                    if event is not None and not event.terminal:
                        progress = event.to_dict()
                        progress.pop("detail_code", None)
                        if progress.get("unit") != "page":
                            for field in ("unit", "completed_units", "total_units"):
                                progress.pop(field, None)
                        active[job_id]["progress"] = progress
            for job_id, job in self.active.items():
                if job["status"] == "queued":
                    queued += 1
                    active[job_id] = {
                        "status": "queued",
                        "queue_position": queued,
                        "waiting_seconds": int(at - job["queued_at"]),
                        "start_remaining_seconds": time_until_start if queued == 1 else None,
                    }
                elif job["status"] == "uploading":
                    active[job_id] = {"status": "uploading"}
            return active

    def result(self, job_id: str) -> JobResult:
        """Load a saved result; OSError or ValueError means it is missing or invalid."""
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid job ID")
        path = package_path(self.root, f"{job_id}/result.json")
        try:
            result = JobResult.from_json(path.read_text(encoding="utf-8"))
        except RecursionError as exc:
            raise ValueError("Saved job result is nested too deeply") from exc
        if result.job_id != job_id:
            raise ValueError("Result belongs to a different job")
        return result

    def artifact(self, job_id: str, role: str) -> Path:
        result = self.result(job_id)
        if result.status not in READY:
            raise ValueError("The job has no successful result")
        descriptors = [item for item in result.artifacts if item.role == role]
        if len(descriptors) != 1:
            raise ValueError("Expected one job artifact")
        item = descriptors[0]
        path = package_path(self.root / job_id, item.reference)
        if role == "review.manual_correction_input":
            if item.reference != "review/manual_correction_input.json":
                raise ValueError("Invalid review reference")
            handoff = json.loads(path.read_text(encoding="utf-8"))
            if handoff.get("source_job_id") != job_id:
                raise ValueError("Review package belongs to a different job")
            raw_manifest = handoff.get("source_manifest")
            allowed = f"../.engine-retained/runs/{job_id}/local_manifest.json"
            if raw_manifest != allowed:
                raise ValueError("Expected a prepared local review manifest")
            package_path(self.root / job_id, allowed[3:]).stat()
        elif path.parent != self.root / job_id / "final" or path.suffix != ".pdf":
            raise ValueError("Invalid numbered PDF reference")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != item.sha256:
                raise ValueError("Artifact digest mismatch")
        return path

    def _has(self, job_id: str, name: str) -> bool:
        try:
            return package_path(self.root, f"{job_id}/{name}").exists()
        except (OSError, ValueError):
            return False

    def list(self) -> list[dict]:
        ids = {
            path.name
            for parent in (self.root, self.uploads)
            for path in parent.iterdir()
            if JOB_ID.fullmatch(path.name) and not path.is_symlink() and path.is_dir()
        }
        active = self._active_snapshot()
        jobs = []
        for job_id in ids:
            try:
                metadata_path = package_path(self.uploads, f"{job_id}/submission.json")
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    raise ValueError("Invalid submission metadata")
            except (OSError, ValueError, RecursionError):
                metadata = {}
            # Saved metadata is display-only; never let a bad field break the whole list.
            filename = metadata.get("filename")
            created_at = metadata.get("created_at")
            job = {
                "id": job_id,
                "filename": filename if isinstance(filename, str) else job_id,
                "created_at": created_at if isinstance(created_at, str) else None,
                "status": "interrupted",
            }
            if job_id in active:
                if metadata and active[job_id]["status"] != "uploading":
                    jobs.append({**job, **active[job_id]})
                continue
            try:
                result = self.result(job_id)
            except FileNotFoundError:
                if not metadata:
                    continue
                if package_path(self.uploads, f"{job_id}/failed").is_file():
                    job.update(status="failed", error={"code": "local_job_failed"})
            except (OSError, ValueError):
                job.update(status="failed", error={"code": "invalid_saved_result"})
            else:
                job.update(status=result.status.value, pages=result.pages)
                if result.failure:
                    job["error"] = {"code": result.failure.code}
                if result.status in READY:
                    job["pdf"] = f"/jobs/{job_id}/pdf"
                    job["review"] = f"/jobs/{job_id}/review/"
                    if result.warnings:
                        job["warnings"] = [warning["message"] for warning in result.warnings]
            if job["status"] == "failed":
                # Fixed names inside the job folder only; never a local path (#546).
                job["diagnostics"] = [name for name in DIAGNOSTICS if self._has(job_id, name)]
            jobs.append(job)
        return sorted(jobs, key=lambda job: (job["created_at"] or "", job["id"]), reverse=True)
