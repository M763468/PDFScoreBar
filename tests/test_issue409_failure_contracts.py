"""Failures stay failures through worker, parent and public engine boundaries."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import fitz
import numpy as np
import pytest

from src.pipeline.detection import current_support_worker as support
from src.pipeline.detection import maintained_source_page_worker as source
from src.pipeline.engine_contract import JobRequest, JobStatus, OutputProfile, ProgressKind
from src.pipeline.engine_executor import PipelineJobExecutor
from src.pipeline.steps.hybrid_consensus import load_json_boxes
from src.pipeline.steps.probe_scan import _load_bands_for_image

# Runs in a real child process. The production helper and SR worker remain the code under test.
SR_FAULT_SCRIPT = r"""
import builtins, contextlib, json, sys, types
from pathlib import Path
import numpy as np
from src.common import preprocessing as pre
from src.pipeline.detection import current_sr_worker as worker
stage = STAGE
pre._perf_span = lambda *a, **k: contextlib.nullcontext()
if stage == "import":
    original_import = builtins.__import__
    def fail_import(name, *a, **k):
        if name == "src.third_party.realesrgan_sr": raise ImportError("injected SR import failure")
        return original_import(name, *a, **k)
    builtins.__import__ = fail_import
else:
    torch = types.ModuleType("torch")
    torch.device = lambda value: value
    torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    sys.modules['torch'] = torch
    sr = types.ModuleType('src.third_party.realesrgan_sr')
    sr.RRDBNet = lambda **kwargs: object()
    class FakeSR:
        def __init__(self, **kwargs):
            if stage == 'initialization': raise RuntimeError('injected SR initialization failure')
        def enhance(self, image, **kwargs):
            if stage == 'inference': raise RuntimeError('injected SR inference failure')
            if stage == 'shape': return image, None
            return np.repeat(np.repeat(image,4,axis=0),4,axis=1), None
    sr.RealESRGANer = FakeSR
    sys.modules['src.third_party.realesrgan_sr'] = sr
    weight = Path(WEIGHT)
    def resolve(*args, **kwargs):
        if stage == 'model': raise FileNotFoundError('injected SR model resolution failure')
        return types.SimpleNamespace(path=weight, scale=4, rrdbnet_kwargs=lambda: {})
    pre.resolve_first_party_sr = resolve
sys.argv = [sys.argv[0], *sys.argv[3:]]
raise SystemExit(worker.main())
"""


def _image(tmp_path):
    path = tmp_path / "page.png"
    cv2.imwrite(str(path), np.full((8, 10, 3), 255, np.uint8))
    return path


def _engine(tmp_path, operation):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    with fitz.open() as doc:
        doc.new_page(width=100, height=100)
        doc.save(inputs / "score.pdf")
    config = tmp_path / "base.yaml"
    config.write_text("inputs:\n  pdf_to_images:\n    dpi: 72\n")

    def runner(*args, **kwargs):
        operation()
        raise AssertionError("failure operation returned success")

    executor = PipelineJobExecutor(
        input_root=inputs,
        artifact_root=tmp_path / "artifacts",
        base_config_path=config,
        source_commit="test",
        job_id_factory=lambda: "failed-job",
        pipeline_runner=runner,
    )
    events = []
    result = executor(
        JobRequest(
            input={"kind": "local_path", "reference": "score.pdf"},
            output_profile=OutputProfile.REVIEW,
        ),
        on_progress=events.append,
    )
    assert result.status is JobStatus.FAILED and result.artifacts == ()
    assert events[-1].kind is ProgressKind.JOB_FAILED
    package = tmp_path / "artifacts/failed-job"
    assert not (package / "final").exists() and not (package / "review").exists()
    assert not (package / ".engine-work").exists()
    return result


@pytest.mark.parametrize("stage", ["import", "model", "initialization", "inference", "shape"])
def test_sr_failure_is_nonzero_parent_error_and_failed_job(tmp_path, monkeypatch, stage):
    image = _image(tmp_path)
    weight = tmp_path / "weights.pth"
    weight.touch()
    shim = tmp_path / "sr_fault.py"
    shim.write_text(
        SR_FAULT_SCRIPT.replace("STAGE", repr(stage)).replace("WEIGHT", repr(str(weight)))
    )
    monkeypatch.setattr(support, "get_pipeline_python", lambda step: [sys.executable, str(shim)])
    result_path = tmp_path / "sr-result.json"
    log = tmp_path / "worker.log"

    def operation():
        support._run_child_worker(
            name="Current x4 SR",
            module="src.pipeline.detection.current_sr_worker",
            request={
                "image": str(image),
                "output": str(tmp_path / "sr.png"),
                "detection": {"sr_scale": 4},
            },
            request_path=tmp_path / "request.json",
            result_path=result_path,
            log_path=log,
            python_step="sr",
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )

    result = _engine(tmp_path, operation)
    assert result.failure is not None
    assert '"status": "failed"' in log.read_text()
    assert not result_path.exists() and not (tmp_path / "sr.png").exists()


@pytest.mark.parametrize("value", ["missing", None, [], {}, {"sr_scale": 2}])
@pytest.mark.parametrize("worker", [support, source])
def test_batch_mode_rejects_missing_null_invalid_before_heavy_work(
    tmp_path, monkeypatch, value, worker
):
    image = _image(tmp_path)
    request = {
        "image": str(image),
        "output_root": str(tmp_path / "support"),
        "baseline_output": str(tmp_path / "baseline"),
        "support_output": str(tmp_path / "support"),
        "project_root": str(tmp_path),
        "profile_name": "maintained_original",
        "run_id": "test",
        "detection": {"sr_scale": 4},
    }
    if value != "missing":
        request["precomputed_sr"] = value
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    monkeypatch.setattr(worker, "_load_request", lambda path: request)
    if worker is support:
        monkeypatch.setattr(
            worker, "_run_child_worker", lambda **k: pytest.fail("heavy child started")
        )
    else:
        monkeypatch.setattr(
            worker,
            "BatchSRVerifiedProfileHybridDetector",
            lambda **k: pytest.fail("baseline started"),
        )
    _engine(tmp_path, lambda: worker.run(path, tmp_path / "result.json"))
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize(
    "payload",
    [
        "{broken",
        "{}",
        '{"predictions":{}}',
        "[[1,2,3]]",
        '[[0,0,"4",5]]',
        "[[0,0,NaN,5]]",
        "[[4,0,1,5]]",
        '[{"barline_location":[0,0,1,2]},{}]',
    ],
)
def test_invalid_component_json_fails_job_instead_of_empty_prediction(tmp_path, payload):
    path = tmp_path / "component.json"
    path.write_text(payload)

    def operation():
        with pytest.raises(ValueError, match="component.json"):
            load_json_boxes(path)
        load_json_boxes(path)

    _engine(tmp_path, operation)


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '{"predictions":[]}',
        "[[0,0,4,5]]",
        '[{"barline_location":[0,0,4,5]}]',
        '{"predictions":[{"orig_bbox":[0,0,4,5]}]}',
    ],
)
def test_valid_empty_and_supported_prediction_schemas(tmp_path, payload):
    path = tmp_path / "valid.json"
    path.write_text(payload)
    assert load_json_boxes(path) == (
        [] if payload in ["[]", '{"predictions":[]}'] else [(0, 0, 4, 5)]
    )


@pytest.mark.parametrize("box", [[0, 0, 0, 5], [0, 0, 4, 0], [0.1, 0, 0.2, 5]])
@pytest.mark.parametrize("schema", ["coordinates", "barline_location", "orig_bbox"])
def test_edge_clipped_boxes_preserve_existing_conversion(tmp_path, box, schema):
    payload = (
        [box]
        if schema == "coordinates"
        else ([{schema: box}] if schema == "barline_location" else {"predictions": [{schema: box}]})
    )
    path = tmp_path / "edge.json"
    path.write_text(json.dumps(payload))
    assert load_json_boxes(path) == load_json_boxes(path, strict=False)


def test_required_rescue_seed_missing_fails_job_but_optional_remains_allowed(tmp_path):
    args = dict(bands_from=tmp_path / "seeds", current_score_name="Score", stem="page_001")
    assert _load_bands_for_image(**args) == []
    _engine(tmp_path, lambda: _load_bands_for_image(**args, require_seed=True))
    with pytest.raises(FileNotFoundError, match="Score/page_001"):
        _load_bands_for_image(**args, require_seed=True)
    seed = tmp_path / "seeds/Score/page_001/pipeline2_no_peak_candidates.json"
    seed.parent.mkdir(parents=True)
    seed.write_text("[]")
    assert _load_bands_for_image(**args, require_seed=True) == []
    seed.write_text("{broken")
    with pytest.raises(ValueError, match="pipeline2_no_peak_candidates.json"):
        _load_bands_for_image(**args, require_seed=True)


@pytest.mark.parametrize("payload", ["{broken", "{}", "[[4,0,1,5]]"])
def test_corrupt_required_rescue_seed_fails_job(tmp_path, payload):
    seed = tmp_path / "seeds/Score/page_001/pipeline2_no_peak_candidates.json"
    seed.parent.mkdir(parents=True)
    seed.write_text(payload)
    _engine(
        tmp_path,
        lambda: _load_bands_for_image(
            bands_from=tmp_path / "seeds",
            current_score_name="Score",
            stem="page_001",
            require_seed=True,
        ),
    )


def test_explicit_develop_modes_preserve_optional_compatibility(tmp_path):
    image = _image(tmp_path)
    assert support._require_precomputed_sr({"sr_mode": "page_local"}, image=image) is None
    path = tmp_path / "broken.json"
    path.write_text("{broken")
    assert load_json_boxes(path, strict=False) == []


@pytest.mark.parametrize("role", ["baseline", "current"])
@pytest.mark.parametrize("payload", ["{broken", '{"unexpected":[]}'])
def test_canonical_consensus_rejects_corrupt_homr(tmp_path, monkeypatch, role, payload):
    from src.pipeline.detection.profile_sources import ProfileHybridDetector

    image = _image(tmp_path)
    detector = ProfileHybridDetector(
        det_cfg={"sr_scale": 4, "enable_sr": True, "hybrid_output_root": str(tmp_path / "hybrid")},
        images=[image],
        run_id="test",
        project_root=tmp_path,
        dry_run=False,
        skip_existing=False,
        profile_name="maintained_original",
    )

    def sources(*, baseline_output, support_output):
        paths = {
            "baseline": baseline_output / "batch" / image.stem / (image.stem + "_detections.json"),
            "current": support_output / "current.json",
        }
        for key, path in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload if key == role else "[]")
        return {image: paths["current"]}, []

    monkeypatch.setattr(detector, "_generate_page_sources", sources)
    with pytest.raises(ValueError, match="Invalid detection JSON"):
        detector.run()
    _engine(tmp_path, detector.run)
    assert not (tmp_path / "hybrid/test/hybrid_results" / f"{image.stem}_hybrid.json").exists()


def test_explicit_develop_source_page_mode_remains_available(tmp_path, monkeypatch):
    image = _image(tmp_path)
    captured = {}

    class DevDetector:
        def __init__(self, **kwargs):
            captured["class"] = "dev"

        def _generate_one_page_sources_in_process(self, **kwargs):
            captured.update(kwargs)
            return {}

    monkeypatch.setattr(source, "VerifiedProfileHybridDetector", DevDetector)
    request = tmp_path / "dev-request.json"
    request.write_text(
        json.dumps(
            {
                "image": str(image),
                "baseline_output": str(tmp_path / "base"),
                "support_output": str(tmp_path / "support"),
                "project_root": str(tmp_path),
                "run_id": "dev",
                "profile_name": "maintained_original",
                "sr_mode": "page_local",
                "detection": {"sr_scale": 4},
            }
        )
    )
    result = tmp_path / "dev-result.json"
    source.run(request, result)
    assert captured["class"] == "dev" and "precomputed_sr" not in captured
    assert json.loads(result.read_text())["sr_execution_scope"] == "page_subprocess"


def test_generic_sr_tolerant_import_contract_stays_explicit(tmp_path, monkeypatch):
    import builtins

    from src.common.preprocessing import apply_advanced_sr

    original = builtins.__import__

    def fail(name, *args, **kwargs):
        if name == "src.third_party.realesrgan_sr":
            raise ImportError("injected")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail)
    image = np.zeros((8, 10, 3), np.uint8)
    returned, _ = apply_advanced_sr(image, strict=False)
    assert returned is image
    with pytest.raises(ImportError, match="injected"):
        apply_advanced_sr(image, strict=True)


BATCH_FAULT_SCRIPT = r"""
import builtins, sys, types
from src.pipeline.detection import current_sr_batch_worker as worker
stage=STAGE
if stage=='import':
    original=builtins.__import__
    def fail(name,*a,**k):
        if name=='src.pipeline.detection.current_sr_runtime':
            raise ImportError('injected batch SR import failure')
        return original(name,*a,**k)
    builtins.__import__=fail
else:
    class Runtime:
        def __init__(self,**kwargs):
            if stage=='model': raise FileNotFoundError('injected SR model resolution failure')
            if stage=='initialization': raise RuntimeError('injected SR initialization failure')
            self.torch=types.SimpleNamespace(cuda=types.SimpleNamespace(reset_peak_memory_stats=lambda:None))
        def enhance(self,image):
            if stage=='inference': raise RuntimeError('injected SR inference failure')
            return image
    module=types.ModuleType('src.pipeline.detection.current_sr_runtime')
    module.CurrentX4SRRuntime=Runtime
    sys.modules[module.__name__]=module
sys.argv=[sys.argv[0],*sys.argv[3:]]
raise SystemExit(worker.main())
"""


@pytest.mark.parametrize("stage", ["import", "model", "initialization", "inference", "shape"])
def test_batch_sr_failure_propagates_through_actual_batch_parent(tmp_path, monkeypatch, stage):
    from src.pipeline.detection import profile_sources_batch_sr as batch

    image = _image(tmp_path)
    shim = tmp_path / "batch_fault.py"
    shim.write_text(BATCH_FAULT_SCRIPT.replace("STAGE", repr(stage)))
    monkeypatch.setattr(batch, "get_pipeline_python", lambda step: [sys.executable, str(shim)])
    detector = batch.BatchSRProfileHybridDetector(
        det_cfg={"sr_scale": 4, "enable_sr": True},
        images=[image],
        run_id="test",
        project_root=Path(__file__).resolve().parents[1],
        dry_run=False,
        skip_existing=False,
        profile_name="maintained_original",
    )
    support_root = tmp_path / "support"
    _engine(tmp_path, lambda: detector._batch_sr_worker(support_output=support_root))
    assert '"status": "failed"' in (support_root / "_sr_batch/worker.log").read_text()
    assert not (support_root / "_sr_batch/result.json").exists()


def test_retained_source_page_worker_log_is_a_bounded_tail(tmp_path):
    from src.pipeline.detection.profile_sources_batch_sr import (
        _MAX_RETAINED_WORKER_LOG_BYTES,
        _bounded_worker_log_tail,
    )

    log_path = tmp_path / "worker.log"
    log_path.write_bytes(b"EARLY-ONLY\n" + b"filler line\n" * 10000 + b"final failure details\n")

    tail = _bounded_worker_log_tail(log_path)

    assert len(tail) <= _MAX_RETAINED_WORKER_LOG_BYTES
    assert b"EARLY-ONLY" not in tail
    assert tail.endswith(b"final failure details\n")


@pytest.mark.parametrize(
    ("mask_case", "error_type"),
    [
        ("unmapped", FileNotFoundError),
        ("missing_file", FileNotFoundError),
        ("unreadable", ValueError),
    ],
)
def test_required_staff_x_domain_fails_closed_before_probe(
    tmp_path, monkeypatch, mask_case, error_type
):
    from src.pipeline.steps import probe_scan

    image = _image(tmp_path)
    mask = tmp_path / "staff-mask.png"
    paths = {} if mask_case == "unmapped" else {image.stem: mask}
    if mask_case == "unreadable":
        mask.write_text("not a valid image")
    monkeypatch.setattr(
        probe_scan,
        "detect_probe_scan",
        lambda **kwargs: pytest.fail("probe scan started without required staff mask"),
    )

    def operation():
        probe_scan.run_probe_scan_batch(
            images=[image],
            output_root=tmp_path / "probe",
            bands_from=None,
            staff_mask_dir=None,
            staff_mask_paths=paths,
            ink_threshold=180,
            detect_probe_kwargs={"scan_x_domain_mode": "staff_mask"},
        )

    with pytest.raises(error_type, match="Required staff mask") as exc_info:
        operation()
    assert f"{image.parent.name}/{image.stem}" in str(exc_info.value)
    if paths:
        assert str(mask) in str(exc_info.value)
    _engine(tmp_path, operation)
    assert not list((tmp_path / "probe").rglob("pipeline2_no_peak_candidates.json"))


@pytest.mark.parametrize(
    ("mode", "mask_case"),
    [
        ("staff_mask", "valid"),
        ("staff_mask", "empty"),
        ("staff_mask_or_existing_boxes", "unmapped"),
        ("staff_mask_or_existing_boxes", "unreadable"),
        ("full_width", "unreadable"),
    ],
)
def test_probe_mask_modes_preserve_valid_and_optional_behavior(
    tmp_path, monkeypatch, mode, mask_case
):
    from src.pipeline.steps import probe_scan

    image = _image(tmp_path)
    mask = tmp_path / "staff-mask.png"
    paths = {} if mask_case == "unmapped" else {image.stem: mask}
    if mask_case in {"valid", "empty"}:
        pixels = np.full((8, 10), 255 if mask_case == "valid" else 0, np.uint8)
        assert cv2.imwrite(str(mask), pixels)
    elif mask_case == "unreadable":
        mask.write_text("not a valid image")

    observed = []

    def detect(**kwargs):
        observed.append(kwargs["staff_mask"].copy())
        return []

    monkeypatch.setattr(probe_scan, "detect_probe_scan", detect)
    processed = probe_scan.run_probe_scan_batch(
        images=[image],
        output_root=tmp_path / "probe",
        bands_from=None,
        staff_mask_dir=None,
        staff_mask_paths=paths,
        ink_threshold=180,
        detect_probe_kwargs={"scan_x_domain_mode": mode},
    )
    assert processed == 1 and len(observed) == 1
    if mask_case == "valid":
        assert np.any(observed[0])
    else:
        assert not np.any(observed[0])


PRIVATE_INPUT_NAME = "Private Recital.pdf"
PRIVATE_DETAIL = "private-exception-detail"


def _recorded_failure(
    root, *, fail_at, error=RuntimeError, invalid_pdf=False, job_id="failed-job", runner=None
):
    """Run one job that fails at ``fail_at`` with a path-bearing exception message."""
    inputs = root / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    if invalid_pdf:
        (inputs / PRIVATE_INPUT_NAME).write_bytes(b"not a PDF")
    else:
        with fitz.open() as doc:
            doc.new_page(width=100, height=100)
            doc.save(inputs / PRIVATE_INPUT_NAME)
    config = root / "base.yaml"
    config.write_text("inputs:\n  pdf_to_images:\n    dpi: 72\n")

    def fail():
        detail = f"{PRIVATE_DETAIL}: {inputs / PRIVATE_INPUT_NAME}"
        if isinstance(error, type):
            raise error(detail)
        raise error

    def default_runner(_config, *, run_id, output_root, telemetry_recorder, **_kwargs):
        run = Path(output_root) / run_id
        run.mkdir(parents=True)
        with telemetry_recorder.stage("measure_construction"):
            pass
        if fail_at == "pipeline_between_stages":
            fail()
        with telemetry_recorder.stage("measure_number_recognition"):
            if fail_at == "pipeline":
                fail()
        return run

    def review(*, review_root, **_kwargs):
        if fail_at == "review":
            fail()
        review_root.mkdir(parents=True)
        (review_root / "manual_correction_input.json").write_text("{}")

    executor = PipelineJobExecutor(
        input_root=inputs,
        artifact_root=root / "artifacts",
        base_config_path=config,
        source_commit="test",
        job_id_factory=lambda: job_id,
        pipeline_runner=runner or default_runner,
        review_materializer=review,
        final_materializer=lambda **_kwargs: fail(),
    )
    events = []
    result = executor(
        JobRequest(
            input={"kind": "local_path", "reference": PRIVATE_INPUT_NAME},
            output_profile=OutputProfile.FINAL,
            caller_reference="private caller reference",
        ),
        on_progress=events.append,
    )
    assert result.status is JobStatus.FAILED
    return result, events, root / "artifacts" / job_id


@pytest.mark.parametrize(
    ("fail_at", "stage", "progress_stage_id"),
    [
        ("pipeline", "pipeline", "measure_number_recognition"),
        ("pipeline_between_stages", "pipeline", None),
        ("review", "review_materialization", None),
        ("final", "artifact_materialization", "artifact_materialization"),
    ],
)
def test_failed_job_keeps_path_free_failure_record(tmp_path, fail_at, stage, progress_stage_id):
    result, _events, package = _recorded_failure(tmp_path, fail_at=fail_at)

    assert {path.name for path in package.iterdir()} == {"failure_record.json", "failure_logs"}
    log = package / "failure_logs/runs/failed-job/pipeline.log"
    cause = log.read_text(encoding="utf-8")
    assert f"Engine attempt failed during {stage}." in cause
    assert "Traceback" in cause and PRIVATE_DETAIL in cause
    text = (package / "failure_record.json").read_text(encoding="utf-8")
    assert json.loads(text) == {
        "job_id": "failed-job",
        "stage": stage,
        "progress_stage_id": progress_stage_id,
        "exception_type": "RuntimeError",
        "failure_category": "internal",
        "failure_code": "internal_error",
        "summary": result.failure.public_message,
    }
    for private in (str(tmp_path), "Private", PRIVATE_DETAIL, "Traceback"):
        assert private not in text


def test_preflight_rejection_keeps_path_free_failure_record(tmp_path):
    result, _events, package = _recorded_failure(tmp_path, fail_at="preflight", invalid_pdf=True)

    text = (package / "failure_record.json").read_text(encoding="utf-8")
    record = json.loads(text)
    assert record["stage"] == "input_validation" and record["progress_stage_id"] is None
    assert record["exception_type"] == "InputSafetyError"
    assert record["failure_code"] == result.failure.code == "input_pdf_invalid"
    assert record["summary"] == result.failure.public_message
    assert str(tmp_path) not in text and "Private" not in text


@pytest.mark.parametrize(
    ("broken_step", "invalid_pdf"),
    [
        # A started attempt already has its job folder, so only preflight can fail mkdir.
        ("mkdir", True),
        ("write", True),
        ("write", False),
        ("replace", True),
        ("replace", False),
    ],
)
def test_unwritable_failure_record_keeps_result_and_cleanup(
    tmp_path, monkeypatch, broken_step, invalid_pdf
):
    options = {"fail_at": "pipeline", "invalid_pdf": invalid_pdf}
    expected, expected_events, expected_package = _recorded_failure(tmp_path / "ok", **options)
    assert (expected_package / "failure_record.json").is_file()
    broken_package = tmp_path / "broken/artifacts/failed-job"
    attempted = []

    def disk_full():
        attempted.append(broken_step)
        raise OSError(errno.ENOSPC, "synthetic disk full")

    original_mkdir, original_dump, original_replace = Path.mkdir, json.dump, Path.replace

    def is_record_temporary(path):
        return path.parent == broken_package and path.name.startswith(".failure_record.json.")

    def mkdir(path, *args, **kwargs):
        if path == broken_package:
            disk_full()
        return original_mkdir(path, *args, **kwargs)

    def dump(value, handle, *args, **kwargs):
        if is_record_temporary(Path(handle.name)):
            handle.write('{"job')
            disk_full()
        return original_dump(value, handle, *args, **kwargs)

    def replace(path, target):
        if is_record_temporary(path):
            disk_full()
        return original_replace(path, target)

    owner, name, fake = {
        "mkdir": (Path, "mkdir", mkdir),
        "write": (json, "dump", dump),
        "replace": (Path, "replace", replace),
    }[broken_step]
    monkeypatch.setattr(owner, name, fake)
    result, events, package = _recorded_failure(tmp_path / "broken", **options)

    assert attempted == [broken_step] and package == broken_package
    actual, reference = result.to_dict(), expected.to_dict()
    actual.pop("resources"), reference.pop("resources")
    assert actual == reference
    assert [(e.kind, e.stage_id) for e in events] == [(e.kind, e.stage_id) for e in expected_events]
    # A preflight rejection never had a job folder, so none may be left behind. A
    # started attempt keeps only the logs that were already retained.
    if invalid_pdf:
        assert not package.exists()
    else:
        assert [path.name for path in package.iterdir()] == ["failure_logs"]


@pytest.mark.parametrize(
    ("free_bytes", "kept"),
    [(64 * 1024 * 1024, {"failure_record.json", "failure_logs"}), (4096, set())],
)
def test_disk_full_job_keeps_diagnostics_only_with_free_space(
    tmp_path, monkeypatch, free_bytes, kept
):
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=free_bytes))

    result, events, package = _recorded_failure(
        tmp_path, fail_at="pipeline", error=OSError(errno.ENOSPC, "synthetic disk full")
    )

    assert result.failure.code == "disk_capacity_exhausted"
    assert events[-1].kind is ProgressKind.JOB_FAILED
    assert {path.name for path in package.iterdir()} == kept


def test_failed_job_retains_only_log_files_from_its_work_tree(tmp_path):
    outside = tmp_path / "outside.log"
    outside.write_text("not part of the job", encoding="utf-8")
    logs = {
        "runs/failed-job/pipeline.log": "pipeline",
        "runs/failed-job/hybrid_output/source_page_workers/images/page_001/worker.log": "page 1",
        "runs/failed-job/hybrid_output/_sr_batch/worker.log": "sr",
        "h/current_homr_worker.log": "homr",
    }

    def runner(_config, *, run_id, output_root, **_kwargs):
        work = Path(output_root).parent
        for name, text in logs.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text + "\n", encoding="utf-8")
        (Path(output_root) / run_id / "page_001.png").write_bytes(b"intermediate")
        (work / "linked.log").symlink_to(outside)
        raise RuntimeError("worker failed")

    result, _events, package = _recorded_failure(tmp_path, fail_at="pipeline", runner=runner)

    assert result.status is JobStatus.FAILED
    retained = package / "failure_logs"
    files = {p.relative_to(retained).as_posix() for p in retained.rglob("*") if not p.is_dir()}
    assert files == set(logs)
    assert (retained / "h/current_homr_worker.log").read_text(encoding="utf-8") == "homr\n"
    cause = (retained / "runs/failed-job/pipeline.log").read_text(encoding="utf-8")
    assert cause.startswith("pipeline\n") and "RuntimeError: worker failed" in cause
    assert not (package / ".engine-work").exists()
    assert outside.read_text(encoding="utf-8") == "not part of the job"


def test_unretainable_logs_keep_result_record_and_cleanup(tmp_path, monkeypatch):
    original_replace = Path.replace

    def replace(path, target):
        if path.suffix == ".log":
            raise OSError(errno.ENOSPC, "synthetic disk full")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)

    result, _events, package = _recorded_failure(tmp_path, fail_at="pipeline")

    assert result.failure.code == "internal_error"
    assert not (package / ".engine-work").exists()
    assert (package / "failure_record.json").is_file()
    assert not list(package.rglob("*.log"))


def test_reexecution_uses_a_separate_failure_record(tmp_path):
    first, _, first_package = _recorded_failure(tmp_path, fail_at="pipeline", job_id="first-job")
    record = first_package / "failure_record.json"
    first_record = record.read_bytes()

    second, _, second_package = _recorded_failure(tmp_path, fail_at="pipeline", job_id="second-job")

    assert first.caller_reference == second.caller_reference
    assert record.read_bytes() == first_record
    assert json.loads(first_record)["job_id"] == first.job_id
    assert (
        json.loads((second_package / "failure_record.json").read_bytes())["job_id"] == second.job_id
    )


def test_failure_record_leaves_existing_temporary_file_untouched(tmp_path):
    package = tmp_path / "artifacts/failed-job"
    package.mkdir(parents=True)
    existing = package / ".failure_record.json.tmp"
    existing.write_text("existing contents", encoding="utf-8")

    _recorded_failure(tmp_path, fail_at="preflight", invalid_pdf=True)

    assert existing.read_text(encoding="utf-8") == "existing contents"
    assert {path.name for path in package.iterdir()} == {existing.name, "failure_record.json"}


def test_failure_record_is_not_written_through_job_folder_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts/failed-job").symlink_to(outside, target_is_directory=True)

    _recorded_failure(tmp_path, fail_at="preflight", invalid_pdf=True)

    assert not list(outside.iterdir())
