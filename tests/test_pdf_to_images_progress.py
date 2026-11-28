import os
import subprocess
import sys
from pathlib import Path

import cv2
import fitz
import pytest
from PIL import Image, ImageDraw

from src.common.pdf_render_scale import pdf_render_matrix
from src.measure_numbering.pipeline import StaffExtractor
from src.pdf_to_images import parse_args, render_pdf_to_memory
from src.pipeline.engine_input_safety import JobSafetyPolicy, validate_local_pdf


def test_render_pdf_to_memory_reports_each_completed_page():
    document = fitz.open()
    try:
        document.new_page(width=100, height=100)
        document.new_page(width=100, height=100)
        source_bytes = document.tobytes()
    finally:
        document.close()

    progress = []
    rendered = render_pdf_to_memory(
        Path("unused.pdf"),
        dpi=72.0,
        pages=[0, 1],
        source_bytes=source_bytes,
        on_page_rendered=lambda completed, source_page_index: progress.append(
            (completed, source_page_index)
        ),
    )

    assert [page_index for page_index, _image in rendered] == [0, 1]
    assert progress == [(1, 0), (2, 1)]


def test_pdf_to_images_cli_requires_explicit_input_and_output_paths():
    with pytest.raises(SystemExit):
        parse_args([])

    args = parse_args(["--pdf", "score.pdf", "--output-dir", "artifacts/rendered"])
    assert args.pdf == Path("score.pdf")
    assert args.output_dir == Path("artifacts/rendered")


def test_pdf_to_images_can_run_as_a_standalone_script(tmp_path):
    script = Path(__file__).resolve().parents[1] / "src" / "pdf_to_images.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--output-dir" in result.stdout


@pytest.mark.parametrize("rotation, size", [(0, (2482, 3508)), (90, (3508, 2482))])
def test_oversized_scan_preflight_and_render_use_matching_dimensions(tmp_path, rotation, size):
    path = tmp_path / "scan.pdf"
    with fitz.open() as document:
        page = document.new_page(width=1449, height=2048)
        page.insert_image(page.rect, pixmap=_scan_pixmap(1449, 2048))
        page.set_rotation(rotation)
        document.save(path)

    metadata = validate_local_pdf(
        path.name,
        allowed_root=tmp_path,
        normalize_oversized_scans=True,
        policy=JobSafetyPolicy(max_render_pixels_per_page=10_000_000),
    )
    _, image = render_pdf_to_memory(path, dpi=300, pages=[0], normalize_oversized_scans=True)[0]
    assert (metadata.pages[0].render_width_px, metadata.pages[0].render_height_px) == size
    assert image.shape[:2] == size[::-1]


def _scan_pixmap(width, height):
    image = Image.new("L", (width, height), "white")
    return fitz.Pixmap(fitz.csGRAY, width, height, image.tobytes(), False)


@pytest.mark.parametrize("kind", ["vector", "partial", "tiled", "detailed", "ordinary"])
def test_pdf_render_matrix_keeps_nominal_scale_for_other_pages(kind):
    width, height = (595, 841) if kind == "ordinary" else (1449, 2048)
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        if kind == "vector":
            page.draw_line((10, 10), (width - 10, 10))
        elif kind == "tiled":
            tile = _scan_pixmap(400, 400)
            page.insert_image(fitz.Rect(0, 0, width, height / 2), pixmap=tile)
            page.insert_image(fitz.Rect(0, height / 2, width, height), pixmap=tile)
        elif kind == "partial":
            page.insert_image(fitz.Rect(10, 10, 400, 400), pixmap=_scan_pixmap(400, 400))
        else:
            size = (3100, 4400) if kind == "detailed" else (600, 840)
            page.insert_image(page.rect, pixmap=_scan_pixmap(*size), keep_proportion=False)
        assert pdf_render_matrix(page, 300, normalize_oversized_scans=True) == fitz.Matrix(
            300 / 72, 300 / 72
        )


def test_normalized_scan_preserves_five_line_staff_groups(tmp_path):
    scan = Image.new("L", (1449, 2048), "white")
    draw = ImageDraw.Draw(scan)
    staff_tops = range(250, 1800, 200)
    for top in staff_tops:
        for y in range(top, top + 5 * 13, 13):
            draw.line((120, y, 1320, y), fill=0, width=4)
    pdf_path = tmp_path / "staff_groups.pdf"
    with fitz.open() as document:
        page = document.new_page(width=scan.width, height=scan.height)
        pixmap = fitz.Pixmap(fitz.csGRAY, scan.width, scan.height, scan.tobytes(), False)
        page.insert_image(page.rect, pixmap=pixmap)
        document.save(pdf_path)

    extractor = StaffExtractor()
    for normalize, expected_staves in [(False, len(staff_tops) * 5), (True, len(staff_tops))]:
        _, image = render_pdf_to_memory(
            pdf_path, dpi=300, pages=[0], normalize_oversized_scans=normalize
        )[0]
        # Supply a clean mask to isolate scale sensitivity in downstream grouping.
        mask = (image[:, :, 0] < 128).astype("uint8") * 255
        mask_path = tmp_path / f"staff_mask_{normalize}.png"
        assert cv2.imwrite(str(mask_path), mask)
        h, w = mask.shape
        assert len(extractor.extract(mask_path, (w, h))) == expected_staves
