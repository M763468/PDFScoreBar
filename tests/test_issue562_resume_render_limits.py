"""Resume and number-layer renders stay within the engine's per-page limits (#562).

Scan normalization accepts pages whose physical size no fixed-DPI render could hold.
Every huge page here exists only as PDF metadata, and rendering is forbidden in the
tests that expect a rejection.
"""

import fitz
import pytest
from PIL import Image
from test_review_correction_history import _checkpoint, _pdf_package

from src.pipeline.engine_input_safety import (
    DEFAULT_JOB_SAFETY_POLICY,
    InputSafetyError,
    validate_local_pdf,
)
from src.pipeline.review.number_layer import (
    ZOOM,
    RenderLimitError,
    require_renderable_document,
    sha,
    strip_returned_layer,
    write_number_layer,
)
from tools.review_correction.history import is_safe_error_text
from tools.review_correction.resume import create_session, prepare_pdf, validate_pdf

# A 72-DPI-style declaration far beyond what a fixed-DPI render could allocate.
HUGE_PAGE = (20_000, 28_000)


def _scan(path, size, *, cropbox=None, annotation=None):
    """One page holding a tiny full-page bitmap; only the declared geometry is large."""
    tiny = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 20, 28), False)
    tiny.clear_with(255)
    with fitz.open() as doc:
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_image(page.rect, pixmap=tiny, keep_proportion=False)
        if annotation is not None:
            note = page.add_rect_annot(fitz.Rect(10, 10, 40, 40))
            note.update()
            doc.xref_set_key(note.xref, "Rect", "[0 0 %d %d]" % annotation)
        if cropbox is not None:
            page.set_cropbox(fitz.Rect(cropbox))
        doc.save(path)
    return path


@pytest.fixture
def no_rendering(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a page or annotation was rasterized before the limit check")

    monkeypatch.setattr(fitz.Page, "get_pixmap", refuse)
    monkeypatch.setattr(fitz.Annot, "get_pixmap", refuse)


def _assert_rejected(call):
    with pytest.raises(RenderLimitError, match="too large for annotated resume") as caught:
        call()
    # The review server forwards this text, so it must survive path sanitizing.
    assert is_safe_error_text(str(caught.value))


def test_normalization_accepts_a_page_that_resume_and_numbering_reject(tmp_path, no_rendering):
    source = _scan(tmp_path / "huge.pdf", HUGE_PAGE)
    with pytest.raises(InputSafetyError, match="render dimension limit"):
        validate_local_pdf(str(source), allowed_root=tmp_path)
    accepted = validate_local_pdf(
        str(source), allowed_root=tmp_path, normalize_oversized_scans=True
    )
    assert accepted.pages[0].render_height_px == 3508

    _assert_rejected(lambda: validate_pdf(source, source))
    # Not reported as a background mismatch, and no layer removal is attempted.
    _assert_rejected(lambda: prepare_pdf(None, source, source, tmp_path / "clean.pdf"))
    output = tmp_path / "numbered.pdf"
    numbering = [{"source_pixels": [2506, 3508], "rows": []}]
    _assert_rejected(lambda: write_number_layer(source, source, numbering, output))
    sidecar = tmp_path / "trusted.layer.json"
    sidecar.write_text('{"output_sha256": "%s", "pages": [{}]}' % sha(source))
    _assert_rejected(
        lambda: strip_returned_layer(source, source, sidecar, source, tmp_path / "stripped.pdf")
    )
    assert not output.exists() and not output.with_suffix(".layer.json").exists()
    assert not (tmp_path / "clean.pdf").exists() and not (tmp_path / "stripped.pdf").exists()


@pytest.mark.parametrize(
    "options",
    [
        # Preflight bounds the CropBox; resume draws the whole MediaBox.
        {"size": HUGE_PAGE, "cropbox": (0, 0, 700, 900)},
        # An annotation is drawn alone over its own rectangle, even beyond the page.
        {"size": (700, 900), "annotation": HUGE_PAGE},
    ],
    ids=["small-cropbox-huge-mediabox", "huge-annotation"],
)
def test_geometry_outside_the_preflight_box_is_rejected(tmp_path, no_rendering, options):
    source = _scan(tmp_path / "source.pdf", **options)
    validate_local_pdf(str(source), allowed_root=tmp_path, normalize_oversized_scans=True)

    _assert_rejected(lambda: validate_pdf(source, source))
    numbering = [{"source_pixels": [700, 900], "rows": []}]
    _assert_rejected(
        lambda: write_number_layer(source, source, numbering, tmp_path / "numbered.pdf")
    )


@pytest.mark.parametrize(
    ("size", "accepted"),
    [
        ((1449, 2048), True),  # The two real scores of #562.
        ((6000, 2666), True),  # 12000 x 5332 px at the layer's zoom.
        ((6000, 2667), False),  # Over the pixel budget.
        ((6001, 100), False),  # Over the side length.
        ((100, 6001), False),
    ],
)
def test_page_limit_matches_the_engine_policy_at_layer_resolution(tmp_path, size, accepted):
    width, height = (side * ZOOM for side in size)
    policy = DEFAULT_JOB_SAFETY_POLICY
    assert accepted == (
        width <= policy.max_render_width_px
        and height <= policy.max_render_height_px
        and width * height <= policy.max_render_pixels_per_page
    )
    with fitz.open(_scan(tmp_path / "source.pdf", size)) as doc:
        if accepted:
            require_renderable_document(doc)
        else:
            with pytest.raises(RenderLimitError):
                require_renderable_document(doc)


def test_resume_raster_is_bounded_by_its_own_scale(tmp_path, monkeypatch):
    """A review raster far wider than the MediaBox must not set an unbounded render."""
    package, annotated = _pdf_package(tmp_path)
    # Tiny to allocate, but it asks for a 60x render of the 200 x 260pt page.
    Image.new("RGB", (12_000, 1), "white").save(package.root / "pages/page_001/source.png")
    render = fitz.Page.get_pixmap
    scales = []

    def record(page, *args, **kwargs):
        scales.append(kwargs["matrix"].a if "matrix" in kwargs else 1.0)
        assert scales[-1] <= ZOOM, "oversized resume raster was rendered"
        return render(page, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_pixmap", record)
    _assert_rejected(lambda: create_session(package, _checkpoint(package), annotated))
    assert scales  # The ordinary correspondence renders ran first.
    assert not list((package.root / "resumed_sessions").iterdir())
