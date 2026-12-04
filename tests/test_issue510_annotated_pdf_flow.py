"""End-to-end contracts for direct annotated-PDF numbering, review, and resume (#510)."""

from __future__ import annotations

import io
import json
import shutil
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import fitz
import numpy as np
import pytest
from PIL import Image, ImageDraw

from docker.distribution_job import prepare_local_review, run_local_job
from src.pdf_to_images import render_pdf_to_memory
from src.pipeline.engine_contract import ErrorCategory, JobRequest, JobStatus, OutputProfile
from src.pipeline.engine_executor import PipelineJobExecutor
from src.pipeline.engine_input_safety import (
    InputSafetyError,
    validate_local_pdf,
)
from src.pipeline.orchestrator import PipelineOrchestrator
from src.pipeline.review.number_layer import note_signature
from src.pipeline.utils.images import resolve_source_page_references
from tools.browser_jobs.jobs import Jobs
from tools.browser_jobs.server import create_server as create_browser_server
from tools.review_correction import application
from tools.review_correction.application import CorrectionApplication
from tools.review_correction.history import digest
from tools.review_correction.resume import create_session
from tools.review_correction.server import ReviewPackage, create_server


def _annotated_score_pdf(
    path: Path,
    *,
    width: float = 300.0,
    height: float = 240.0,
    cropbox: tuple[float, float, float, float] | None = (15.0, 15.0, 285.0, 225.0),
    with_annotations: bool = True,
    ink_color: tuple[float, float, float] = (1.0, 0.0, 0.0),
) -> Path:
    """Create a synthetic PDF with a crisp 5-line staff and optional native annotations."""
    background = Image.new("RGB", (int(width * 2), int(height * 2)), "white")
    draw = ImageDraw.Draw(background)
    for y in (160, 172, 184, 196, 208):
        draw.line([(160, y), (520, y)], fill=(0, 0, 0), width=3)
    encoded = io.BytesIO()
    background.save(encoded, format="PNG")
    with fitz.open() as doc:
        page = doc.new_page(width=width, height=height)
        page.insert_image(page.rect, stream=encoded.getvalue())
        if cropbox is not None:
            page.set_cropbox(fitz.Rect(*cropbox))
        if with_annotations:
            ink = page.add_ink_annot([[(180, 130), (240, 140)]])
            ink.set_colors(stroke=ink_color)
            ink.update()
            circle = page.add_circle_annot(fitz.Rect(200, 160, 230, 190))
            circle.set_colors(stroke=(0.0, 0.0, 1.0))
            circle.update()
        doc.save(path)
    return path


def _fake_pipeline_runner_factory(
    *,
    measure_number: int = 12,
    top_staff_bbox: list[int] | None = None,
):
    """Build a runner stub that invokes real PDF rendering and emits numbering_final.json."""

    def fake_runner(config_path, *, run_id, output_root, **_kwargs):
        from src.pipeline.core import load_yaml

        config = load_yaml(config_path)
        run_dir = Path(output_root) / run_id
        orchestrator = PipelineOrchestrator(config, run_id, run_dir)
        source_sha, selected, sizes = orchestrator._run_pdf_to_images()
        images = sorted((run_dir / "inputs" / "images").glob("*.png"))
        pdf_opts = config["inputs"]["pdf_to_images"]
        references = resolve_source_page_references(
            config,
            images,
            rendered_this_run=True,
            rendered_source_sha256=source_sha,
            rendered_source_pages=selected,
            rendered_page_sizes_points=sizes,
            rendered_include_annots=bool(pdf_opts.get("include_annots", True)),
            rendered_render_box=str(pdf_opts.get("render_box", "cropbox")),
        )
        manifest_pages = []
        for index, (image, reference) in enumerate(zip(images, references, strict=True)):
            page_id = image.stem
            with Image.open(image) as probe:
                w_px, h_px = probe.size
            staff_bbox = top_staff_bbox or [
                round(w_px * 80 / 300),
                round(h_px * 80 / 240),
                round(w_px * 260 / 300),
                round(h_px * 105 / 240),
            ]
            numbering_path = run_dir / "outputs" / page_id / "numbering_final.json"
            numbering_path.parent.mkdir(parents=True, exist_ok=True)
            numbering_path.write_text(
                json.dumps(
                    {
                        "pages": [
                            {
                                "page_number": index + 1,
                                "width": w_px,
                                "height": h_px,
                                "systems": [
                                    {
                                        "staves": [{"bbox": staff_bbox}],
                                        "measures": [
                                            {"number": measure_number + index, "bbox": staff_bbox}
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            Image.new("RGB", (w_px, h_px), "white").save(
                run_dir / "outputs" / page_id / "numbering_overlay.png"
            )
            (run_dir / "intermediate" / page_id).mkdir(parents=True, exist_ok=True)
            (run_dir / "intermediate" / page_id / "numbering_base.json").write_text(
                numbering_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            barlines = run_dir / "intermediate" / page_id / "barlines.json"
            barlines.write_text(
                json.dumps(
                    {
                        "boxes": [
                            {
                                "bbox": [
                                    staff_bbox[0],
                                    staff_bbox[1],
                                    staff_bbox[0] + 2,
                                    staff_bbox[3],
                                ]
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (run_dir / "intermediate" / page_id / "overrides_mmr.json").write_text(
                json.dumps({"measure_overrides": []}), encoding="utf-8"
            )
            manifest_pages.append(
                {
                    "page_id": page_id,
                    "image_path": str(image),
                    "barlines_json": str(barlines),
                    "source_reference": reference,
                    "status": {
                        "page_index": index + 1,
                        "excluded_by_user": False,
                        "blank_page": False,
                        "staff_detect_failed": False,
                    },
                }
            )
        (run_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "run_dir": str(run_dir),
                    "config": config,
                    "pages": manifest_pages,
                }
            ),
            encoding="utf-8",
        )
        return run_dir

    return fake_runner


def test_preflight_detects_annotations_and_rejects_all_unsupported_inputs(tmp_path, monkeypatch):
    valid = _annotated_score_pdf(tmp_path / "valid.pdf")
    meta = validate_local_pdf(
        valid.name, allowed_root=tmp_path, render_dpi=72.0, preserve_annotations=True
    )
    assert meta.has_annotations is True
    assert meta.to_dict()["has_annotations"] is True
    # Measured against MediaBox (300x240), not CropBox (270x210).
    assert (meta.pages[0].render_width_px, meta.pages[0].render_height_px) == (300, 240)

    clean = _annotated_score_pdf(tmp_path / "clean.pdf", with_annotations=False)
    assert (
        validate_local_pdf(
            clean.name, allowed_root=tmp_path, preserve_annotations=True
        ).has_annotations
        is False
    )

    # 1. Partial or reordered pages
    two_page = tmp_path / "two_page.pdf"
    with fitz.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=200, height=200)
            note = page.add_ink_annot([[(40, 40), (80, 50)]])
            note.update()
        doc.save(two_page)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(
            two_page.name, allowed_root=tmp_path, requested_pages=[1], preserve_annotations=True
        )
    assert exc_info.value.code == "annotated_pdf_partial_pages_unsupported"
    assert exc_info.value.category is ErrorCategory.INVALID_REQUEST

    # 2. Embedded files
    emb = tmp_path / "embedded.pdf"
    with fitz.open(valid) as doc:
        doc.embfile_add("extra.txt", b"hello")
        doc.save(emb)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(emb.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_embedded_files_unsupported"

    # 3. Rotation and non-zero MediaBox origin
    rotated = tmp_path / "rotated.pdf"
    with fitz.open(valid) as doc:
        doc[0].set_rotation(90)
        doc.save(rotated)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(rotated.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_geometry_unsupported"

    shifted = tmp_path / "shifted.pdf"
    with fitz.open(valid) as doc:
        doc[0].set_mediabox(fitz.Rect(10, 10, 310, 250))
        doc.save(shifted)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(shifted.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_geometry_unsupported"

    # 4. Interactive links
    linked = tmp_path / "linked.pdf"
    with fitz.open(valid) as doc:
        doc[0].insert_link(
            {
                "kind": fitz.LINK_URI,
                "from": fitz.Rect(10, 10, 50, 30),
                "uri": "https://example.invalid",
            }
        )
        doc.save(linked)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(linked.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_links_unsupported"

    # 5. Unsupported annotation type
    unsupported_annot = tmp_path / "text_annot.pdf"
    with fitz.open(valid) as doc:
        doc[0].add_text_annot((50, 50), "note").update()
        doc.save(unsupported_annot)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(unsupported_annot.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_annotation_type_unsupported"

    # 6. Render limit exceeded on huge MediaBox or annotation rect BEFORE any rasterization
    def forbid_render(*_args, **_kwargs):
        raise AssertionError("get_pixmap must not be called during preflight rejection")

    monkeypatch.setattr(fitz.Page, "get_pixmap", forbid_render)
    monkeypatch.setattr(fitz.Annot, "get_pixmap", forbid_render)
    huge_annot = tmp_path / "huge_annot.pdf"
    with fitz.open(valid) as doc:
        note = doc[0].add_rect_annot(fitz.Rect(10, 10, 40, 40))
        note.update()
        doc.xref_set_key(note.xref, "Rect", "[0 0 20000 28000]")
        doc.save(huge_annot)
    with pytest.raises(InputSafetyError) as exc_info:
        validate_local_pdf(huge_annot.name, allowed_root=tmp_path, preserve_annotations=True)
    assert exc_info.value.code == "annotated_pdf_render_limit_exceeded"
    assert exc_info.value.category is ErrorCategory.RESOURCE


def test_render_pdf_to_memory_and_orchestrator_explicit_mediabox_annots_false(tmp_path):
    pdf = _annotated_score_pdf(tmp_path / "score.pdf")
    _, img_default = render_pdf_to_memory(pdf, dpi=72.0, pages=[0])[0]
    _, img_clean_mediabox = render_pdf_to_memory(
        pdf, dpi=72.0, pages=[0], include_annots=False, render_box="mediabox"
    )[0]
    # Default uses CropBox (270x210); mediabox uses full (300x240) and excludes red ink.
    assert img_default.shape[:2] == (210, 270)
    assert img_clean_mediabox.shape[:2] == (240, 300)
    # Red annotation pixels (BGR: high R, low B/G) must not appear in annots=False image.
    red_pixels = np.sum((img_clean_mediabox[:, :, 2] > 180) & (img_clean_mediabox[:, :, 0] < 80))
    assert red_pixels == 0

    with pytest.raises(ValueError, match="render_box"):
        render_pdf_to_memory(pdf, dpi=72.0, pages=[0], render_box="trimbox")

    config = {
        "inputs": {
            "pdf_path": str(pdf),
            "pdf_to_images": {
                "dpi": 72.0,
                "pages": "1",
                "include_annots": False,
                "render_box": "mediabox",
            },
        },
        "steps": {"pdf_to_images": True},
        "outputs": {"review": {"manual_correction_package": True}},
    }
    run_dir = tmp_path / "run"
    orchestrator = PipelineOrchestrator(config, "annots-false", run_dir)
    source_sha, selected, sizes = orchestrator._run_pdf_to_images()
    assert sizes == {0: [300.0, 240.0]}
    refs = resolve_source_page_references(
        config,
        sorted((run_dir / "inputs/images").glob("*.png")),
        rendered_this_run=True,
        rendered_source_sha256=source_sha,
        rendered_source_pages=selected,
        rendered_page_sizes_points=sizes,
        rendered_include_annots=False,
        rendered_render_box="mediabox",
    )
    assert refs[0]["render_box"] == "mediabox"
    assert refs[0]["include_annots"] is False

    # Cache provenance rejects mismatch in include_annots or render_box.
    mismatched = json.loads(json.dumps(config))
    mismatched["inputs"]["pdf_to_images"]["include_annots"] = True
    with pytest.raises(ValueError, match="annotation rendering mode"):
        PipelineOrchestrator(
            mismatched, "annots-false", run_dir, skip_existing=True
        )._load_cached_pdf_render_provenance()

    mismatched_box = json.loads(json.dumps(config))
    mismatched_box["inputs"]["pdf_to_images"]["render_box"] = "cropbox"
    with pytest.raises(ValueError, match="render box"):
        PipelineOrchestrator(
            mismatched_box, "annots-false", run_dir, skip_existing=True
        )._load_cached_pdf_render_provenance()


def test_executor_run_local_job_review_apply_and_roundtrip_survives_move(tmp_path, monkeypatch):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    pdf_path = _annotated_score_pdf(input_dir / "Mozart K527 書き込み.pdf")
    output_root = tmp_path / "results"
    base_config = tmp_path / "base.yaml"
    base_config.write_text(
        """
run:
  run_id: test
  output_root: ignored
inputs:
  pdf_to_images:
    dpi: 72
steps:
  pdf_to_images: true
outputs: {}
""".lstrip(),
        encoding="utf-8",
    )

    runner = _fake_pipeline_runner_factory(measure_number=12)

    def executor_factory(**kwargs):
        return PipelineJobExecutor(
            base_config_path=base_config,
            pipeline_runner=runner,
            **kwargs,
        )

    result = run_local_job(
        pdf_path,
        output_root,
        output_name="Mozart_K527_書き込み",
        job_id_factory=lambda: "job-0123456789ab",
        executor_factory=executor_factory,
    )
    assert result.status is JobStatus.SUCCEEDED
    job_dir = output_root / "job-0123456789ab"
    final_files = list((job_dir / "final").iterdir())
    assert [p.name for p in final_files] == ["Mozart_K527_書き込み_score_numbered.pdf"]
    initial_pdf = final_files[0]
    with fitz.open(initial_pdf) as out_doc, fitz.open(pdf_path) as orig_doc:
        assert out_doc[0].cropbox == orig_doc[0].cropbox
        assert out_doc[0].mediabox == orig_doc[0].mediabox
        assert note_signature(out_doc, out_doc[0]) == note_signature(orig_doc, orig_doc[0])
        assert out_doc[0].get_text().split() == ["12"]

    # Check retained attestation, display_image, and handoff metadata without path leaks.
    attestation = job_dir / ".engine-retained" / "initial_numbered" / "attestation.json"
    assert attestation.is_file()
    handoff_path = job_dir / "review" / "manual_correction_input.json"
    handoff_text = handoff_path.read_text(encoding="utf-8")
    assert str(tmp_path) not in handoff_text
    assert ".engine-work" not in handoff_text
    handoff_payload = json.loads(handoff_text)
    assert handoff_payload["annotated_source"]["has_annotations"] is True
    assert handoff_payload["annotated_source"]["source_sha256"] == digest(pdf_path.read_bytes())
    assert handoff_payload["pages"][0]["display_image"] == "pages/page_001/display.png"

    source_img = Image.open(job_dir / "review" / "pages/page_001/source.png")
    display_img = Image.open(job_dir / "review" / "pages/page_001/display.png")
    assert source_img.size == display_img.size
    # Detection image has no red ink; display image has red ink.
    src_arr = np.asarray(source_img)
    disp_arr = np.asarray(display_img)
    assert np.sum((src_arr[:, :, 0] > 180) & (src_arr[:, :, 2] < 80)) == 0
    assert np.sum((disp_arr[:, :, 0] > 180) & (disp_arr[:, :, 2] < 80)) > 0

    # Open review server and verify /api/pages reports annotations=True
    server = create_server(handoff_path, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/api/pages")
        resp = conn.getresponse()
        assert resp.status == 200
        pages_data = json.loads(resp.read())
        assert pages_data["session"] == {"id": None, "annotations": True}
        assert pages_data["pages"][0]["display_image"] == "pages/page_001/display.png"
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # Apply a correction on the initial annotated review package (preserving annotations).
    def corrected_engine(handoff_arg, **kwargs):
        assert kwargs["generate_final_pdf"] is False
        run = kwargs["output_root"] / kwargs["run_id"]
        (run / "review").mkdir(parents=True)
        (run / "review/correction_summary.json").write_text("{}")
        out = run / "outputs/page_001/numbering_final.json"
        out.parent.mkdir(parents=True)
        out.write_text(
            json.dumps(
                {
                    "pages": [
                        {
                            "systems": [
                                {
                                    "staves": [{"bbox": [80, 80, 260, 105]}],
                                    "measures": [{"number": 45, "bbox": [80, 80, 260, 105]}],
                                }
                            ]
                        }
                    ]
                }
            )
        )
        return run

    monkeypatch.setattr(application, "apply_corrections_and_rerun", corrected_engine)
    pkg = ReviewPackage(handoff_path)
    pkg.record_correction(0, "barline_construction", [])
    app = CorrectionApplication(pkg, handoff_path)
    app.start()
    app.thread.join(5)
    corrected_pdf = app.result()
    assert corrected_pdf.name == "Mozart_K527_書き込み_score_numbered.pdf"
    with fitz.open(corrected_pdf) as corr_doc, fitz.open(pdf_path) as orig_doc:
        assert corr_doc[0].get_text().split() == ["45"]
        assert corr_doc[0].cropbox == orig_doc[0].cropbox
        assert note_signature(corr_doc, corr_doc[0]) == note_signature(orig_doc, orig_doc[0])

    # Fail closed if retained source.pdf is missing/changed in checkpoint context.
    with pkg.history.transaction():
        cp = pkg.history.capture()

    # Move the entire job directory (#543) and verify MobileSheets-like roundtrip from BOTH:
    # (a) initial generated PDF, and (b) corrected PDF.
    moved_root = tmp_path / "moved" / "job-0123456789ab"
    moved_root.parent.mkdir(parents=True)
    shutil.move(job_dir, moved_root)
    prepare_local_review(moved_root)
    moved_handoff = moved_root / "review" / "manual_correction_input.json"
    moved_pkg = ReviewPackage(moved_handoff)

    # (a) Roundtrip from initial generated PDF with new annotation + changed CropBox + garbage=4
    with fitz.open(moved_root / "final" / "Mozart_K527_書き込み_score_numbered.pdf") as doc:
        doc[0].set_cropbox(fitz.Rect(20, 20, 280, 220))
        doc[0].add_freetext_annot(fitz.Rect(210, 40, 270, 60), "MS1").update()
        returned_initial = doc.tobytes(garbage=4, deflate=True)

    session_a = create_session(moved_pkg, cp, returned_initial)
    resumed_a_handoff = (
        moved_pkg.root / f"resumed_sessions/{session_a}/review/manual_correction_input.json"
    )
    app_a = CorrectionApplication(ReviewPackage(resumed_a_handoff), resumed_a_handoff)
    app_a.start()
    app_a.thread.join(5)
    with fitz.open(app_a.result()) as doc_a:
        assert sorted(doc_a[0].get_text().split()) == ["45", "MS1"]
        assert doc_a[0].cropbox == fitz.Rect(20, 20, 280, 220)
        assert len(list(doc_a[0].annots())) == 3

    # (b) Roundtrip from corrected PDF
    with fitz.open(
        moved_pkg.root
        / "application_runs/attempt_0001/corrected/final/Mozart_K527_書き込み_score_numbered.pdf"
    ) as doc:
        doc[0].add_freetext_annot(fitz.Rect(210, 70, 270, 90), "MS2").update()
        returned_corrected = doc.tobytes(garbage=4, deflate=True)

    session_b = create_session(moved_pkg, cp, returned_corrected)
    resumed_b_handoff = (
        moved_pkg.root / f"resumed_sessions/{session_b}/review/manual_correction_input.json"
    )
    app_b = CorrectionApplication(ReviewPackage(resumed_b_handoff), resumed_b_handoff)
    app_b.start()
    app_b.thread.join(5)
    with fitz.open(app_b.result()) as doc_b:
        assert sorted(doc_b[0].get_text().split()) == ["45", "MS2"]
        assert len(list(doc_b[0].annots())) == 3


def test_executor_blocks_unsafe_placement_and_application_fails_closed_without_source(
    tmp_path, monkeypatch
):
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    pdf = _annotated_score_pdf(input_dir / "blocked.pdf")
    # Put an annotation directly over the whole page so safe placement is impossible.
    with fitz.open(pdf) as doc:
        note = doc[0].add_rect_annot(doc[0].rect)
        note.set_colors(stroke=(1, 1, 1), fill=(1, 1, 1))
        note.update()
        doc.save(input_dir / "blocked_full.pdf")

    base_config = tmp_path / "base.yaml"
    base_config.write_text(
        "run:\n  run_id: t\n  output_root: ignored\ninputs:\n  pdf_to_images:\n    dpi: 72\nsteps:\n  pdf_to_images: true\noutputs: {}\n",
        encoding="utf-8",
    )
    executor = PipelineJobExecutor(
        input_root=input_dir,
        artifact_root=tmp_path / "artifacts",
        base_config_path=base_config,
        pipeline_runner=_fake_pipeline_runner_factory(measure_number=12),
        job_id_factory=lambda: "job-blocked",
    )
    result = executor(
        JobRequest(
            input={"kind": "local_path", "reference": "blocked_full.pdf"},
            output_profile=OutputProfile.REVIEW,
        )
    )
    assert result.status is JobStatus.FAILED
    assert result.failure is not None
    assert result.failure.code == "number_placement_blocked"
    assert not (tmp_path / "artifacts/job-blocked/final").exists()
    assert not (tmp_path / "artifacts/job-blocked/review").exists()

    # Verify application fails closed when retained source.pdf is missing or tampered.
    pkg_root = tmp_path / "tamper_pkg"
    review = pkg_root / "review"
    (review / "pages/page_001").mkdir(parents=True)
    Image.new("RGB", (300, 240), "white").save(review / "pages/page_001/source.png")
    (review / "pages/page_001/numbering_final.json").write_text("{}")
    (review / "pages/page_001/barlines_review.json").write_text("[]")
    (review / "pages/page_001/mmr_overrides.json").write_text("{}")
    (pkg_root / "manifest.json").write_text(
        json.dumps({"config": {"inputs": {}, "steps": {}, "outputs": {}}, "pages": []})
    )
    handoff = review / "manual_correction_input.json"
    handoff.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "manual_correction_input",
                "annotated_source": {
                    "schema_version": 1,
                    "source_sha256": "0" * 64,
                    "has_annotations": True,
                },
                "pages": [
                    {
                        "page_id": "page_001",
                        "page_number": 1,
                        "source_image": "pages/page_001/source.png",
                        "numbering_final": "pages/page_001/numbering_final.json",
                        "barlines_review": "pages/page_001/barlines_review.json",
                        "mmr_overrides": "pages/page_001/mmr_overrides.json",
                        "correction_output": "corrections",
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(
        application, "apply_corrections_and_rerun", lambda h, **kw: kw["output_root"] / kw["run_id"]
    )
    bad_pkg = ReviewPackage(handoff)
    bad_app = CorrectionApplication(bad_pkg, handoff)
    bad_app.start()
    bad_app.thread.join(5)
    snap = bad_pkg.state.snapshot()
    assert snap["package"]["last_application"]["status"] == "failed"
    assert "provenance" in snap["package"]["last_application"]["error"].lower()


def test_browser_job_preserves_japanese_filename_for_annotated_pdf(tmp_path):
    pdf_bytes = _annotated_score_pdf(tmp_path / "src.pdf").read_bytes()
    base_config = tmp_path / "base.yaml"
    base_config.write_text(
        "run:\n  run_id: t\n  output_root: ignored\ninputs:\n  pdf_to_images:\n    dpi: 72\nsteps:\n  pdf_to_images: true\noutputs: {}\n",
        encoding="utf-8",
    )
    runner = _fake_pipeline_runner_factory(measure_number=12)

    def run_job(
        pdf, output, pages, *, output_name=None, job_id_factory=None, on_progress=None, **_kwargs
    ):
        return run_local_job(
            pdf,
            output,
            pages,
            output_name=output_name,
            job_id_factory=job_id_factory,
            on_progress=on_progress,
            executor_factory=lambda **kw: PipelineJobExecutor(
                base_config_path=base_config,
                pipeline_runner=runner,
                **kw,
            ),
        )

    browser_results = tmp_path / "browser_results"
    browser_results.mkdir()
    jobs = Jobs(browser_results, run_job=run_job)
    try:
        with create_browser_server(jobs, port=0) as server:
            port = server.server_port
            origin = f"http://127.0.0.1:{port}"
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                from urllib.parse import quote

                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "POST",
                    "/api/jobs",
                    body=pdf_bytes,
                    headers={
                        "Origin": origin,
                        "Content-Type": "application/pdf",
                        "X-PDF-Name": quote("運命 Va 指案.pdf"),
                    },
                )
                resp = conn.getresponse()
                assert resp.status == 200
                job_id = json.loads(resp.read())["id"]
                conn.close()
                jobs.worker.shutdown(wait=True)

                final_pdf = jobs.artifact(job_id, "final.score_numbered_pdf")
                assert final_pdf.name == "運命_Va_指案_score_numbered.pdf"
                with fitz.open(final_pdf) as doc:
                    assert doc[0].get_text().split() == ["12"]
                    assert len(list(doc[0].annots())) == 2
            finally:
                server.shutdown()
                thread.join()
    finally:
        jobs.close()
