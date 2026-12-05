from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from src.pipeline.engine_contract import ArtifactDescriptor, JobResult, JobStatus, ProgressEvent
from src.pipeline.engine_input_safety import ValidatedPageMetadata, ValidatedPdfMetadata
from src.pipeline.engine_telemetry import (
    SCORE_DETECTION_AFTER_SR,
    SOURCE_PAGE_COMPLETED_DETAIL_CODE,
    SR_COMPLETED_DETAIL_CODE,
)
from tools.browser_jobs.jobs import MAX_BYTES, TIMING_STAGES, Jobs, exclusive_root
from tools.browser_jobs.server import create_server
from tools.browser_jobs.timing_history import (
    FILENAME,
    MAX_RECORDS,
    TimingHistory,
    TimingRecord,
    Workload,
)
from tools.browser_jobs.timing_history import MAX_BYTES as MAX_HISTORY_BYTES
from tools.review_correction.history import atomic_bytes


@pytest.fixture
def local_app(tmp_path):
    running, release = Event(), Event()

    def run(pdf, output, pages, *, job_id_factory, on_progress):
        assert pdf.name == "score.pdf"
        job_id = job_id_factory()
        on_progress(ProgressEvent(job_id, 1, "stage_started", "input_validation"))
        running.set()
        assert release.wait(5)
        assert pages == [1]
        data = pdf.read_bytes()
        package = output / job_id
        reference = "final/score_score_numbered.pdf"
        atomic_bytes(package / reference, data)
        result = JobResult(
            job_id=job_id,
            status=JobStatus.SUCCEEDED,
            provenance=dict(engine_version="1", pipeline_version="1", source_commit="test"),
            pages=dict(requested=1, processed=1, skipped=0),
            warnings=({"code": "final_materialization_warning", "message": "Check page 1."},),
            artifacts=(
                ArtifactDescriptor(
                    artifact_id="final.pdf",
                    role="final.score_numbered_pdf",
                    location_kind="relative_path",
                    reference=reference,
                    media_type="application/pdf",
                    sha256=hashlib.sha256(data).hexdigest(),
                ),
            ),
        )
        atomic_bytes(package / "result.json", result.to_json().encode())

    jobs = Jobs(tmp_path, run_job=run)
    with create_server(jobs, port=0) as server:
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"

        def request(method, url, body=None, headers=None):
            client = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                client.request(method, url, body=body, headers=headers or {})
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()

        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield jobs, origin, request, running, release
        finally:
            release.set()
            server.shutdown()
            thread.join()
            jobs.close()


def wait_until_finished(jobs: Jobs):
    deadline = monotonic() + 5
    while jobs.active and monotonic() < deadline:
        sleep(0.01)
    assert not jobs.active


def test_queue_progress_result_restart_and_mixup(local_app):
    jobs, origin, request, running, release = local_app
    headers = {
        "Origin": origin,
        "Content-Type": "application/pdf",
        "X-PDF-Name": "%E6%A5%BD%E8%AD%9C.pdf",
        "X-PDF-Pages": "1",
    }
    status, body = request("POST", "/api/jobs", b"%PDF-first", headers)
    assert status == 200
    first = json.loads(body)["id"]
    assert running.wait(3)
    status, body = request("POST", "/api/jobs", b"%PDF-second", headers)
    assert status == 200
    second = json.loads(body)["id"]
    assert first != second
    assert request("POST", "/api/jobs", b"third", headers)[0] == 409
    listed = {job["id"]: job for job in json.loads(request("GET", "/api/jobs")[1])["jobs"]}
    assert listed[first]["filename"] == "楽譜.pdf"
    assert listed[first]["progress"]["stage_id"] == "input_validation"
    activity = listed[first]["activity"]
    assert activity["stage_number"] == 2
    assert "score_detection" in activity["remaining_stages"]
    assert activity["overall_fraction"] is None
    assert activity["remaining_seconds"] is None
    assert listed[second]["status"] == "queued"
    assert listed[second]["queue_position"] == 1
    assert listed[second]["start_remaining_seconds"] is None
    assert request("GET", f"/jobs/{first}/pdf")[0] == 404
    release.set()
    wait_until_finished(jobs)
    listed = {job["id"]: job for job in json.loads(request("GET", "/api/jobs")[1])["jobs"]}
    assert listed[first]["warnings"] == ["Check page 1."]
    assert "activity" not in listed[first]
    assert "queue_position" not in listed[second]
    for job_id, pdf in ((first, b"%PDF-first"), (second, b"%PDF-second")):
        assert request("GET", f"/jobs/{job_id}/pdf") == (200, pdf)
    restarted = Jobs(jobs.root)
    try:
        assert {job["id"] for job in restarted.list()} == {first, second}
        assert restarted.artifact(first, "final.score_numbered_pdf").read_bytes() == b"%PDF-first"
    finally:
        restarted.close()
    result = jobs.root / second / "result.json"
    saved = result.read_bytes()
    result.write_bytes((jobs.root / first / "result.json").read_bytes())
    assert request("GET", f"/jobs/{second}/pdf")[0] == 404
    result.write_bytes(saved)
    pdf = jobs.root / second / "final/score_score_numbered.pdf"
    pdf.unlink()
    pdf.symlink_to(jobs.root / first / "final/score_score_numbered.pdf")
    assert request("GET", f"/jobs/{second}/pdf")[0] == 404
    assert request("GET", f"/jobs/{first}/pdf") == (200, b"%PDF-first")


def test_loopback_and_upload_validation(local_app):
    jobs, origin, request, _, _ = local_app
    headers = {"Origin": origin, "Content-Type": "application/pdf", "X-PDF-Name": "score.pdf"}
    assert request("GET", "/api/jobs", headers={"Host": "example.test"})[0] == 403
    assert request("GET", "/api/jobs", headers={"Origin": "null"})[0] == 403
    for changes, expected in [
        ({"Origin": "https://example.test"}, 403),
        ({"Origin": ""}, 403),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Length": str(MAX_BYTES + 1)}, 413),
        ({"X-PDF-Name": "..%2Fscore.pdf"}, 400),
        ({"X-PDF-Name": "C%3A%5Cscore.pdf"}, 400),
        ({"X-PDF-Pages": "0,1"}, 400),
    ]:
        assert request("POST", "/api/jobs", b"x", {**headers, **changes})[0] == expected
    assert request("POST", "/api/jobs?config=secret", b"x", headers)[0] == 404
    assert request("GET", "/jobs/../pdf")[0] == 404
    assert jobs.list() == []


def test_interrupted_submission_and_exclusive_root(tmp_path: Path):
    with exclusive_root(tmp_path):
        with pytest.raises(BlockingIOError), exclusive_root(tmp_path):
            pass
    job_id = "job-" + "a" * 32
    metadata = tmp_path / ".browser-jobs" / job_id / "submission.json"
    atomic_bytes(metadata, b'{"filename":"score.pdf"}')
    jobs = Jobs(tmp_path)
    try:
        assert jobs.list() == [
            {
                "id": job_id,
                "filename": "score.pdf",
                "created_at": None,
                "status": "interrupted",
            }
        ]
    finally:
        jobs.close()


def test_failed_jobs_list_only_saved_diagnostic_names(tmp_path: Path):
    (tmp_path / "results").mkdir()
    jobs = Jobs(tmp_path / "results")
    try:
        recorded, silent = "job-" + "a" * 32, "job-" + "b" * 32
        for job_id in (recorded, silent):
            atomic_bytes(jobs.uploads / job_id / "submission.json", b'{"filename":"score.pdf"}')
            atomic_bytes(jobs.uploads / job_id / "failed", b"")
        atomic_bytes(jobs.root / recorded / "failure_record.json", b"{}")
        atomic_bytes(jobs.root / recorded / "failure_logs/runs/pipeline.log", b"private")
        outside = tmp_path / "outside"
        outside.mkdir()
        (jobs.root / silent).mkdir()
        (jobs.root / silent / "failure_logs").symlink_to(outside, target_is_directory=True)

        listed = {job["id"]: job for job in jobs.list()}

        assert listed[recorded]["diagnostics"] == ["failure_record.json", "failure_logs"]
        assert listed[silent]["diagnostics"] == []
        assert str(tmp_path) not in json.dumps(listed)
    finally:
        jobs.close()


def test_corrupt_saved_jobs_do_not_break_listing_or_revisits(local_app):
    jobs, origin, request, _, release = local_app
    release.set()
    headers = {
        "Origin": origin,
        "Content-Type": "application/pdf",
        "X-PDF-Name": "score.pdf",
        "X-PDF-Pages": "1",
    }
    status, body = request("POST", "/api/jobs", b"%PDF-good", headers)
    assert status == 200
    good = json.loads(body)["id"]
    wait_until_finished(jobs)
    good_result = (jobs.root / good / "result.json").read_bytes()
    deep = b"[" * 100_000 + b"]" * 100_000
    valid_metadata = b'{"filename":"saved.pdf","created_at":"2026-01-01T00:00:00Z"}'
    bad_types = json.loads(good_result)
    bad_types["pages"]["requested"] = "1"
    corrupt = {
        "job-" + "1" * 32: (b'{"filename":{},"created_at":{}}', None),
        "job-" + "2" * 32: (b'{"filename":["x"],"created_at":5}', None),
        "job-" + "3" * 32: (valid_metadata, json.dumps(bad_types).encode()),
        "job-" + "4" * 32: (valid_metadata, deep),
        "job-" + "5" * 32: (deep, deep),
        "job-" + "6" * 32: (deep, None),
    }
    for job_id, (metadata, result) in corrupt.items():
        atomic_bytes(jobs.uploads / job_id / "submission.json", metadata)
        if result is not None:
            atomic_bytes(jobs.root / job_id / "result.json", result)
    saved = {path: path.read_bytes() for path in jobs.root.rglob("*.json")}

    status, body = request("GET", "/api/jobs")
    assert status == 200
    listed = {job["id"]: job for job in json.loads(body)["jobs"]}
    restarted = Jobs(jobs.root)
    try:
        assert {job["id"]: job for job in restarted.list()} == listed
    finally:
        restarted.close()
    assert listed[good]["status"] == "succeeded"
    assert listed[good]["pdf"] == f"/jobs/{good}/pdf"
    for job_id in ("job-" + "1" * 32, "job-" + "2" * 32):
        assert listed[job_id] == {
            "id": job_id,
            "filename": job_id,
            "created_at": None,
            "status": "interrupted",
        }
    for job_id in ("job-" + "3" * 32, "job-" + "4" * 32, "job-" + "5" * 32):
        assert listed[job_id]["status"] == "failed"
        assert listed[job_id]["error"] == {"code": "invalid_saved_result"}
        assert "pdf" not in listed[job_id] and "review" not in listed[job_id]
        assert request("GET", f"/jobs/{job_id}/pdf")[0] == 404
    assert listed["job-" + "3" * 32]["filename"] == "saved.pdf"
    assert listed["job-" + "5" * 32]["filename"] == "job-" + "5" * 32
    assert "job-" + "6" * 32 not in listed
    assert request("GET", f"/jobs/{good}/pdf") == (200, b"%PDF-good")
    assert {path: path.read_bytes() for path in jobs.root.rglob("*.json")} == saved


def _write_ready_job(root: Path, job_id: str, *, browser_submission: bool) -> None:
    job_dir = root / job_id
    review = job_dir / "review"
    page = review / "pages" / "page_001"
    page.mkdir(parents=True)
    (page / "source.png").write_bytes(b"image")
    for name in ("numbering_final.json", "mmr_overrides.json", "barlines_review.json"):
        (page / name).write_text("{}", encoding="utf-8")
    (page / "numbering_final.json").write_text(json.dumps({"systems": [{"index": 0}]}))
    retained_manifest = job_dir / ".engine-retained" / "runs" / job_id / "local_manifest.json"
    retained_manifest.parent.mkdir(parents=True)
    retained_manifest.write_text(
        json.dumps({"config": {"inputs": {}, "steps": {}, "outputs": {}}}), encoding="utf-8"
    )
    handoff_bytes = json.dumps(
        {
            "schema_version": 1,
            "kind": "manual_correction_input",
            "source_job_id": job_id,
            "source_manifest": f"../.engine-retained/runs/{job_id}/local_manifest.json",
            "pages": [
                {
                    "page_id": "page_001",
                    "page_number": 1,
                    "source_image": "pages/page_001/source.png",
                    "numbering_final": "pages/page_001/numbering_final.json",
                    "mmr_overrides": "pages/page_001/mmr_overrides.json",
                    "barlines_review": "pages/page_001/barlines_review.json",
                    "correction_output": "corrections",
                }
            ],
        }
    ).encode("utf-8")
    handoff_path = review / "manual_correction_input.json"
    atomic_bytes(handoff_path, handoff_bytes)
    result = JobResult(
        job_id=job_id,
        status=JobStatus.SUCCEEDED,
        provenance=dict(engine_version="1", pipeline_version="1", source_commit="test"),
        pages=dict(requested=1, processed=1, skipped=0),
        artifacts=(
            ArtifactDescriptor(
                artifact_id="review.input",
                role="review.manual_correction_input",
                location_kind="relative_path",
                reference="review/manual_correction_input.json",
                media_type="application/json",
                sha256=hashlib.sha256(handoff_bytes).hexdigest(),
            ),
        ),
    )
    atomic_bytes(job_dir / "result.json", result.to_json().encode("utf-8"))
    if browser_submission:
        atomic_bytes(
            root / ".browser-jobs" / job_id / "submission.json",
            json.dumps({"filename": "score.pdf", "created_at": "2026-01-01T00:00:00Z"}).encode(
                "utf-8"
            ),
        )


def _assert_no_browser_path_leak(reason: str, body: bytes, *needles: str) -> None:
    text = f"{reason}\n{body.decode('utf-8', errors='replace')}"
    assert not re.search(
        r"resumed_sessions|manual_correction_input\.json|Traceback|\[Errno|\[WinError"
        r"|(?:^|[\s'\"(\[{:=])[A-Za-z]:[\\/]|\\\\"
        r"|(?:^|[\s'\"(\[{:=])/(?:home|tmp|var|opt|workspace|Users|mnt|private)/",
        text,
        re.IGNORECASE,
    ), text
    for needle in needles:
        if len(needle) > 1:
            assert needle.lower() not in text.lower(), (needle, text)


# Below a job, a resumed review session writes its checkpoints at
#   <job>/review/resumed_sessions/s_<32 hex>/review/history/checkpoints/cp_<64 hex>/<temp>
# (job id: 12+ hex; session and checkpoint ids: fixed formats of the review contract), about
# 200 characters. The portable keeps its own root at <= 40 characters for that reason
# (#535); pytest's per-test directory on Windows (...\Temp\pytest-of-<user>\pytest-<n>\
# <test name>0) is long enough to push the checkpoint path past MAX_PATH (#553 F3). So the
# cross-job test runs in a short directory created directly in the temporary directory.
_SESSION_CHECKPOINT_TAIL = (
    "/job-"
    + "a" * 12
    + "/review/resumed_sessions/s_"
    + "e" * 32
    + "/review/history/checkpoints/cp_"
    + "0" * 64
    + "/.checkpoint.json.xxxxxxxx"
)
_WINDOWS_MAX_PATH = 260


@pytest.fixture
def short_root() -> Path:
    root = Path(tempfile.mkdtemp(prefix="pb"))
    try:
        if sys.platform == "win32":
            assert len(str(root)) + len(_SESSION_CHECKPOINT_TAIL) < _WINDOWS_MAX_PATH, (
                f"temporary directory {root} is too long for the review checkpoint paths; "
                "set TEMP to a shorter directory"
            )
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cross_job_review_session_rejected_without_path_disclosure(short_root: Path):
    job_a = "job-" + "a" * 12
    job_b = "job-" + "b" * 12
    job_c = "job-" + "c" * 12
    _write_ready_job(short_root, job_a, browser_submission=True)
    _write_ready_job(short_root, job_b, browser_submission=False)

    session_a = "s_" + "e" * 32
    session_review = short_root / job_a / "review" / "resumed_sessions" / session_a / "review"
    session_page = session_review / "pages" / "page_001"
    session_page.mkdir(parents=True)
    (session_page / "source.png").write_bytes(b"image")
    for name in ("numbering_final.json", "mmr_overrides.json", "barlines_review.json"):
        (session_page / name).write_text("{}", encoding="utf-8")
    (session_page / "numbering_final.json").write_text(json.dumps({"systems": [{"index": 0}]}))
    (session_review / "manual_correction_input.json").write_text(
        (short_root / job_a / "review" / "manual_correction_input.json").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )

    atomic_bytes(
        short_root / ".browser-jobs" / job_c / "submission.json",
        b'{"filename":"broken.pdf","created_at":"2026-01-01T00:00:00Z"}',
    )
    atomic_bytes(short_root / ".browser-jobs" / job_c / "failed", b"")

    jobs = Jobs(short_root)
    try:
        with create_server(jobs, port=0) as server:
            port = server.server_port
            origin = f"http://127.0.0.1:{port}"

            def request(method, url, body=None, headers=None):
                client = HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    client.request(method, url, body=body, headers=headers or {})
                    response = client.getresponse()
                    return response.status, response.reason, response.read()
                finally:
                    client.close()

            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                original = f"/jobs/{job_a}/review/"
                assert request("GET", original)[0] == 200
                assert request("GET", original + "?sess")[0] == 400
                assert request("GET", original + "?session=")[0] == 400
                assert request("GET", original + "?session=" + session_a)[0] == 200
                assert request("GET", f"/jobs/{job_b}/review/?session={session_a}")[0] == 404
                assert (
                    request("GET", f"/jobs/{job_a}/review/api/state?session={session_a}")[0] == 200
                )
                assert (
                    request("GET", f"/jobs/{job_a}/review/api/pages?session={session_a}")[0] == 200
                )
                save_headers = {"Origin": origin, "Content-Type": "application/json"}
                save_body = json.dumps(
                    {"page": 0, "correction_type": "barline_construction", "items": []}
                ).encode("utf-8")
                assert (
                    request(
                        "POST",
                        f"/jobs/{job_a}/review/api/save?session={session_a}",
                        body=save_body,
                        headers=save_headers,
                    )[0]
                    == 200
                )

                for method, route, body, headers in (
                    ("GET", f"/jobs/{job_b}/review/api/state?session={session_a}", None, {}),
                    ("GET", f"/jobs/{job_b}/review/api/pages?session={session_a}", None, {}),
                    ("GET", f"/jobs/{job_b}/review/api/checkpoints?session={session_a}", None, {}),
                    (
                        "POST",
                        f"/jobs/{job_b}/review/api/save?session={session_a}",
                        save_body,
                        save_headers,
                    ),
                    (
                        "POST",
                        f"/jobs/{job_b}/review/api/apply?session={session_a}",
                        b"{}",
                        save_headers,
                    ),
                    ("GET", f"/jobs/{job_c}/review/api/state?session={session_a}", None, {}),
                ):
                    status, reason, content = request(method, route, body=body, headers=headers)
                    assert status == 404
                    _assert_no_browser_path_leak(
                        reason,
                        content,
                        str(short_root),
                        short_root.name,
                        job_a,
                        job_b,
                        job_c,
                        session_a,
                    )

                for route in (
                    f"/jobs/{job_b}/review/api/state?session=../../other",
                    f"/jobs/{job_b}/review/api/state?session=",
                ):
                    status, reason, content = request("GET", route)
                    assert status == 400
                    _assert_no_browser_path_leak(
                        reason,
                        content,
                        str(short_root),
                        short_root.name,
                        job_b,
                    )

                assert (
                    request(
                        "POST",
                        f"/jobs/{job_b}/review/api/save",
                        body=save_body,
                        headers={
                            "Origin": "https://example.test",
                            "Content-Type": "application/json",
                        },
                    )[0]
                    == 403
                )
                status, reason, content = request(
                    "POST",
                    "/api/jobs",
                    body=b"%PDF-1.4",
                    headers={
                        "Origin": origin,
                        "Content-Type": "application/pdf",
                        "X-PDF-Name": "%FF.pdf",
                    },
                )
                assert status == 400
                assert "Choose a PDF filename" in reason
                body_text = content.decode("utf-8", errors="replace").lower()
                assert "codec" not in body_text and "can't decode" not in body_text
            finally:
                server.shutdown()
                thread.join()
    finally:
        jobs.close()


def test_other_scores_supply_estimates_after_restart_and_publication_failure_does_not(
    tmp_path, monkeypatch
):
    clock = 100
    monkeypatch.setattr("tools.browser_jobs.jobs.monotonic", lambda: clock)
    monkeypatch.setattr("tools.browser_jobs.jobs.runtime_identity", lambda: "test-runtime")
    at_publication = []
    views = []

    def run(pdf, output, pages, *, job_id_factory, on_progress, on_input_validated):
        nonlocal clock
        data = pdf.read_bytes()
        meta = ValidatedPdfMetadata(
            "private.pdf",
            hashlib.sha256(data).hexdigest(),
            len(data),
            1,
            (1,),
            300,
            (ValidatedPageMetadata(1, 1000, 1000, 1000000),),
            1000000,
        )
        on_input_validated(meta, "a" * 64)
        job_id = job_id_factory()
        on_progress(ProgressEvent(job_id, 0, "job_started", "job"))
        for index, stage in enumerate(TIMING_STAGES[1:-1], start=1):
            clock += 10
            if stage == SCORE_DETECTION_AFTER_SR:
                on_progress(
                    ProgressEvent(
                        job_id,
                        index,
                        "stage_progress",
                        "score_detection",
                        detail_code=SR_COMPLETED_DETAIL_CODE,
                    )
                )
            else:
                on_progress(ProgressEvent(job_id, index, "stage_started", stage))
            if stage == "pdf_render":
                views.append(next(job["activity"] for job in jobs.list() if job["id"] == job_id))
        clock += 10
        on_progress(ProgressEvent(job_id, len(TIMING_STAGES), "job_succeeded", "job"))
        at_publication.append(next(job for job in jobs.list() if job["id"] == job_id))
        clock += 10
        if data == b"fail":
            raise OSError("test local publication failure")
        result = JobResult(
            job_id=job_id,
            status=JobStatus.SUCCEEDED,
            provenance=dict(engine_version="1", pipeline_version="1", source_commit="test"),
            pages=dict(requested=1, processed=1, skipped=0),
        )
        atomic_bytes(output / job_id / "result.json", result.to_json().encode())

    def submit(data):
        job_id = jobs.submit(BytesIO(data), len(data), "score.pdf", [1])
        wait_until_finished(jobs)
        return next(job for job in jobs.list() if job["id"] == job_id)["status"]

    jobs = Jobs(tmp_path, run_job=run)
    try:
        assert [submit(data) for data in (b"fail", b"one", b"two", b"three")] == [
            "failed",
            "succeeded",
            "succeeded",
            "succeeded",
        ]
    finally:
        jobs.close()
    assert len(jobs.timings.records) == 3
    history = jobs.uploads / FILENAME
    assert "private.pdf" not in history.read_text()

    jobs = Jobs(tmp_path, run_job=run)
    try:
        assert submit(b"other score") == "succeeded"
        assert all(view["remaining_seconds"] is None for view in views[:4])
        assert views[-1]["remaining_seconds"] == [80, 80]
        assert views[-1]["overall_fraction"] == pytest.approx(2 / 10)
        assert all(job["status"] == "running" and "pdf" not in job for job in at_publication)
        assert all(job["activity"]["stage_id"] == "local_publication" for job in at_publication)

        def cannot_write(*args):
            raise OSError("test timing storage failure")

        monkeypatch.setattr("tools.browser_jobs.timing_history.atomic_bytes", cannot_write)
        assert submit(b"still succeeds") == "succeeded"
    finally:
        jobs.close()


def test_timing_history_corruption_and_incompatible_workloads(tmp_path):
    workload = Workload("a" * 64, "b" * 64, 3, 3_000_000, 1_000_000)
    history = TimingHistory(tmp_path, "runtime", 2)
    history.add(TimingRecord(workload, True, (1, 2)))
    history.add(TimingRecord(workload, False, (2, 3)))
    close = Workload("c" * 64, workload.config, 4, 4_000_000, 1_000_000)
    too_large = Workload("c" * 64, workload.config, 4, 4_000_000, 2_000_000)
    other_config = Workload("c" * 64, "d" * 64, 3, 3_000_000, 1_000_000)
    for mismatch in (workload, too_large, other_config):
        assert history.references(mismatch) == ((), False)
    assert history.references(close) == (((2, 3),), False)
    assert TimingHistory(tmp_path, "other-runtime", 2).records == []
    assert TimingHistory(tmp_path, "runtime", 3).records == []
    (tmp_path / FILENAME).write_text("{malformed")
    assert TimingHistory(tmp_path, "runtime", 2).records == []


def test_timing_history_selects_three_closest_distinct_scores(tmp_path):
    target = Workload("0" * 64, "a" * 64, 4, 4_000_000, 1_000_000)
    history = TimingHistory(tmp_path, "runtime", 2)
    for index, pixels in enumerate((900_000, 1_380_000, 1_100_000, 1_050_000), start=1):
        workload = Workload(str(index) * 64, target.config, 4, 4 * pixels, pixels)
        history.add(TimingRecord(workload, index == 1, (index, 7)))
    history.add(TimingRecord(target, False, (0, 1)))
    assert history.references(target) == (((4, 7), (3, 7), (1, 7)), True)


def _history_record(index: int) -> TimingRecord:
    workload = Workload(f"{index:064x}", "a" * 64, 2, 2_000_000, 1_000_000)
    return TimingRecord(workload, False, (1, index + 1))


def test_timing_history_rejects_boolean_schema_and_oversized_files(tmp_path):
    history = TimingHistory(tmp_path, "runtime", 2)
    history.add(_history_record(1))
    path = tmp_path / FILENAME
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, "schema": True}))
    assert TimingHistory(tmp_path, "runtime", 2).records == []
    path.write_bytes(b" " * (MAX_HISTORY_BYTES + 1))
    assert TimingHistory(tmp_path, "runtime", 2).records == []


def test_timing_history_keeps_only_newest_records_and_ignores_symlinked_file(tmp_path):
    history = TimingHistory(tmp_path, "runtime", 2)
    for index in range(1, MAX_RECORDS + 4):
        history.add(_history_record(index))
    stored = TimingHistory(tmp_path, "runtime", 2).records
    assert len(stored) == MAX_RECORDS
    assert stored[0] == _history_record(4)
    assert stored[-1] == _history_record(MAX_RECORDS + 3)

    outside = tmp_path / "outside.json"
    outside.write_text("untouched")
    path = tmp_path / "linked" / FILENAME
    path.parent.mkdir()
    path.symlink_to(outside)
    linked = TimingHistory(path.parent, "runtime", 2)
    assert linked.records == []
    linked.add(_history_record(1))
    assert outside.read_text() == "untouched"


def test_source_page_counts_stay_with_their_job_across_reloads_and_failure(tmp_path):
    reported, release = Event(), Event()
    sinks = []

    def run(pdf, output, pages, *, job_id_factory, on_progress):
        job_id = job_id_factory()
        sinks.append((job_id, on_progress))
        for sequence, stage in enumerate(TIMING_STAGES[:4]):
            on_progress(ProgressEvent(job_id, sequence, "stage_started", stage))

        def source_page(sequence, completed, owner=job_id):
            on_progress(
                ProgressEvent(
                    owner,
                    sequence,
                    "stage_progress",
                    "score_detection",
                    page_number=completed,
                    completed_units=completed,
                    total_units=19,
                    unit="page",
                    detail_code=SOURCE_PAGE_COMPLETED_DETAIL_CODE,
                )
            )

        if len(sinks) == 1:
            source_page(10, 2)
            source_page(10, 5)  # duplicate sequence
            source_page(9, 1)  # out of order
            source_page(11, 7, "job-" + "f" * 32)  # another job's event
            reported.set()
            assert release.wait(5)
        raise OSError("test engine failure")

    jobs = Jobs(tmp_path, run_job=run)
    try:
        first, second = (jobs.submit(BytesIO(b"x"), 1, "score.pdf", [1]) for _ in range(2))
        assert reported.wait(3)
        for _ in range(2):  # a reload reads the same server state
            listed = {job["id"]: job for job in jobs.list()}
            progress = listed[first]["progress"]
            assert (progress["completed_units"], progress["total_units"]) == (2, 19)
            assert "detail_code" not in progress
            assert listed[first]["activity"]["detection_source_pages"] is True
            assert "activity" not in listed[second] and "progress" not in listed[second]
        release.set()
        wait_until_finished(jobs)
        for job in jobs.list():
            assert job["status"] == "failed"
            assert "activity" not in job and "progress" not in job
    finally:
        release.set()
        jobs.close()
