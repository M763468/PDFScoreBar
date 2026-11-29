import json
from pathlib import Path

import fitz
import numpy as np
import pytest
from PIL import Image, ImageDraw

from src.pipeline.review.final_output import (
    CorrectedFinalOutputError,
    _draw_row_start_labels,
    _page_staff_spacing,
    materialize_corrected_final_outputs,
    score_staff_spacing_points,
)
from src.pipeline.review.number_layer import records_from_run


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _setup_final_output_fixture(tmp_path: Path, *, output_name: str = "Corrected Score"):
    original_run = tmp_path / "original_run"
    review_dir = original_run / "review"
    page_dir = review_dir / "pages" / "page_001"
    page_dir.mkdir(parents=True)

    Image.new("RGB", (300, 200), "white").save(page_dir / "source.png")

    # Original review-package numbering intentionally starts at 1. The final
    # materializer must use the corrected rerun output below, not this file.
    _write_json(
        page_dir / "numbering_final.json",
        {
            "pages": [
                {
                    "page_number": 1,
                    "width": 300,
                    "height": 200,
                    "systems": [
                        {
                            "staves": [{"bbox": [80, 60, 260, 100]}],
                            "measures": [{"number": 1, "bbox": [90, 60, 160, 100]}],
                        }
                    ],
                    "empty_systems": [],
                }
            ]
        },
    )

    handoff_path = review_dir / "manual_correction_input.json"
    _write_json(
        handoff_path,
        {
            "schema_version": 1,
            "kind": "manual_correction_input",
            "output_name": output_name,
            "pages": [
                {
                    "page_id": "page_001",
                    "page_number": 1,
                    "source_image": "pages/page_001/source.png",
                    "page_size_points": [72, 48],
                    "numbering_final": "pages/page_001/numbering_final.json",
                    "correction_output": "corrections",
                }
            ],
        },
    )

    corrected_run = tmp_path / "corrected_run"
    _write_json(
        corrected_run / "outputs" / "page_001" / "numbering_final.json",
        {
            "pages": [
                {
                    "page_number": 1,
                    "width": 300,
                    "height": 200,
                    "systems": [
                        {
                            "staves": [{"bbox": [80, 60, 260, 100]}],
                            "measures": [
                                {"number": 42, "bbox": [90, 60, 160, 100]},
                                {"number": 43, "bbox": [160, 60, 240, 100]},
                            ],
                        }
                    ],
                    "empty_systems": [],
                }
            ]
        },
    )
    return handoff_path, corrected_run


def test_final_pdf_summary_uses_physical_page_without_changing_correction_numbering(tmp_path):
    handoff, corrected_run = _setup_final_output_fixture(tmp_path)
    payload = json.loads(handoff.read_text())
    payload["pages"][0]["source_page_number"] = 3
    _write_json(handoff, payload)
    summary = materialize_corrected_final_outputs(
        handoff_path=handoff, corrected_run_dir=corrected_run
    )
    assert summary["pages"][0]["page_number"] == 3
    assert summary["pages"][0]["row_labels"][0]["page_number"] == 3
    assert summary["pages"][0]["row_labels"][0]["row_start_measure_number"] == 42
    assert json.loads(handoff.read_text())["pages"][0]["page_number"] == 1


@pytest.mark.parametrize("staff_height, should_warn", [(20, True), (50, False)])
def test_final_output_warns_about_many_thin_systems(tmp_path, staff_height, should_warn):
    handoff, run = _setup_final_output_fixture(tmp_path)
    image_path = handoff.parent / "pages" / "page_001" / "source.png"
    Image.new("RGB", (300, 4000), "white").save(image_path)
    handoff_payload = json.loads(handoff.read_text())
    handoff_payload["pages"][0].update(source_page_number=5, page_size_points=[72, 960])
    _write_json(handoff, handoff_payload)
    numbering_path = run / "outputs" / "page_001" / "numbering_final.json"
    numbering = json.loads(numbering_path.read_text())
    page = numbering["pages"][0]
    page["height"] = 4000
    page["systems"] = [
        {
            "staves": [{"bbox": [80, top, 260, top + staff_height]}],
            "measures": [{"number": i, "bbox": [90, top, 160, top + staff_height]}],
        }
        for i, top in enumerate(range(90, 3500, 90), start=1)
    ]
    _write_json(numbering_path, numbering)

    summary = materialize_corrected_final_outputs(handoff_path=handoff, corrected_run_dir=run)
    assert Path(summary["final_pdf"]).is_file()
    if should_warn:
        assert len(summary["warnings"]) == 1
        assert summary["warnings"][0].startswith("Page 5: detected 37 systems")
    else:
        assert summary["warnings"] == []


def test_final_output_warns_about_number_jump_on_suppressed_first_row(tmp_path):
    handoff, run = _setup_final_output_fixture(tmp_path)
    numbering_path = run / "outputs" / "page_001" / "numbering_final.json"
    numbering = json.loads(numbering_path.read_text())
    measures = numbering["pages"][0]["systems"][0]["measures"]
    measures[0]["number"] = 1
    measures[1]["number"] = 111
    _write_json(numbering_path, numbering)

    summary = materialize_corrected_final_outputs(handoff_path=handoff, corrected_run_dir=run)
    assert summary["warnings"] == [
        "Page 1: measure numbers jump from 1 to 111 within one system. "
        "Check the printed multi-measure rest count."
    ]
    assert summary["pages"][0]["rendered_row_labels"] == 0


def test_materialize_corrected_final_outputs_creates_clean_pdf_and_review_summary(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)

    summary = materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
    )

    final_pdf = corrected_run / "final" / "Corrected_Score_score_numbered.pdf"
    assert final_pdf.exists()
    assert [path.name for path in (corrected_run / "final").iterdir()] == [final_pdf.name]
    assert summary["final_pdf"] == str(final_pdf)

    review_summary_path = corrected_run / "review" / "corrected_final_summary.json"
    assert review_summary_path.exists()
    review_summary = json.loads(review_summary_path.read_text(encoding="utf-8"))
    assert review_summary["summary_path"] == str(review_summary_path)
    assert review_summary["page_count"] == 1
    assert review_summary["pages"][0]["rendered_row_labels"] == 1
    assert review_summary["pages"][0]["row_labels"][0]["row_start_measure_number"] == 42
    assert review_summary["warnings"] == []
    with fitz.open(final_pdf) as document:
        assert document.page_count == 1
        assert document[0].rect.width == pytest.approx(72)
        assert document[0].rect.height == pytest.approx(48)


def test_materialize_corrected_final_outputs_uses_cross_page_final_numbers_for_row_labels(
    tmp_path,
):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))

    for page_number, first_measure_number in ((2, 44), (3, 1), (4, 0), (5, 2)):
        page_id = f"page_{page_number:03d}"
        source_path = handoff_path.parent / "pages" / page_id / "source.png"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (300, 200), "white").save(source_path)
        _write_json(
            corrected_run / "outputs" / page_id / "numbering_final.json",
            {
                "pages": [
                    {
                        "page_number": page_number,
                        "width": 300,
                        "height": 200,
                        "systems": [
                            {
                                "staves": [{"bbox": [80, 60, 260, 100]}],
                                "measures": [
                                    {
                                        "number": first_measure_number,
                                        "bbox": [90, 60, 160, 100],
                                    }
                                ],
                            }
                        ],
                        "empty_systems": [],
                    }
                ]
            },
        )
        handoff["pages"].append(
            {
                "page_id": page_id,
                "page_number": page_number,
                "source_image": f"pages/{page_id}/source.png",
                "numbering_final": f"pages/{page_id}/numbering_final.json",
                "correction_output": "corrections",
            }
        )
    handoff_path.write_text(json.dumps(handoff, indent=2), encoding="utf-8")

    materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
    )

    summary = json.loads(
        (corrected_run / "review" / "corrected_final_summary.json").read_text(encoding="utf-8")
    )
    assert [
        [label["row_start_measure_number"] for label in page["row_labels"]]
        for page in summary["pages"]
    ] == [[42], [44], [], [0], [2]]
    reset_page = summary["pages"][2]
    assert reset_page["rendered_row_labels"] == 0
    assert reset_page["suppressed_number_one_rows"] == ["row_001"]
    assert all("no row-start labels" not in warning for warning in summary["warnings"])
    assert (
        json.loads((corrected_run / "outputs/page_003/numbering_final.json").read_text())["pages"][
            0
        ]["systems"][0]["measures"][0]["number"]
        == 1
    )


def test_materialize_corrected_final_outputs_uses_explicit_output_name(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path, output_name="ignored")

    materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
        output_name="custom score name",
    )

    assert (corrected_run / "final" / "custom_score_name_score_numbered.pdf").exists()


@pytest.mark.parametrize(
    ("handoff_fields", "explicit_name", "expected_name"),
    [
        ({"source_pdf": "/input/My Orchestra Score.pdf"}, None, "My_Orchestra_Score"),
        ({"source_pdf": "/input/楽章協会 第九.pdf"}, None, "楽章協会_第九"),
        ({"input_pdf": r"C:\\scores\\piece_score_numbered.pdf"}, None, "piece"),
        ({}, "../outside/score", "corrected"),
        ({}, None, "corrected"),
    ],
)
def test_materialize_corrected_final_outputs_uses_safe_source_name_or_fallback(
    tmp_path, handoff_fields, explicit_name, expected_name
):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    payload = json.loads(handoff_path.read_text(encoding="utf-8"))
    payload.pop("output_name", None)
    payload.update(handoff_fields)
    handoff_path.write_text(json.dumps(payload), encoding="utf-8")

    summary = materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
        output_name=explicit_name,
    )

    assert Path(summary["final_pdf"]).name == f"{expected_name}_score_numbered.pdf"
    assert Path(summary["final_pdf"]).resolve().is_relative_to((corrected_run / "final").resolve())


def test_materialize_corrected_final_outputs_bounds_long_multibyte_source_name(tmp_path):
    long_cjk_stem = "楽" * 79  # 237 UTF-8 bytes; + ".pdf" is 241 bytes (valid on 255-byte fs)
    handoff_path, corrected_run = _setup_final_output_fixture(
        tmp_path,
        output_name=f"{long_cjk_stem}.pdf",
    )

    summary = materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
    )

    final_pdf = Path(summary["final_pdf"])
    assert final_pdf.is_file()
    assert final_pdf.name.endswith("_score_numbered.pdf")
    assert len(final_pdf.name.encode("utf-8")) <= 255
    assert len(summary["output_name"].encode("utf-8")) <= 200


def test_materialize_corrected_final_outputs_uses_page_uniform_label_size(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    _write_json(
        corrected_run / "outputs" / "page_001" / "numbering_final.json",
        {
            "pages": [
                {
                    "page_number": 1,
                    "width": 300,
                    "height": 260,
                    "systems": [
                        {
                            "staves": [{"bbox": [80, 60, 260, 100]}],
                            "measures": [{"number": 42, "bbox": [90, 60, 160, 100]}],
                        },
                        {
                            "staves": [{"bbox": [80, 140, 260, 230]}],
                            "measures": [{"number": 47, "bbox": [90, 140, 160, 230]}],
                        },
                    ],
                    "empty_systems": [],
                }
            ]
        },
    )

    materialize_corrected_final_outputs(
        handoff_path=handoff_path,
        corrected_run_dir=corrected_run,
    )

    review_summary_path = corrected_run / "review" / "corrected_final_summary.json"
    review_summary = json.loads(review_summary_path.read_text(encoding="utf-8"))
    row_labels = review_summary["pages"][0]["row_labels"]
    assert [label["row_start_measure_number"] for label in row_labels] == [42, 47]
    assert len({label["label_font_size"] for label in row_labels}) == 1


@pytest.mark.parametrize(
    ("page_points", "raster_scale", "expected_font"),
    [([730, 1032], 1, 9), ([1460, 2064], 1, 9), ([1460, 2064], 2, 18)],
)
def test_label_size_and_gap_follow_page_layout_and_raster_resolution(
    tmp_path, page_points, raster_scale, expected_font
):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    handoff = json.loads(handoff_path.read_text())
    page = handoff["pages"][0]
    page["page_size_points"] = page_points
    _write_json(handoff_path, handoff)
    source = handoff_path.parent / page["source_image"]
    Image.new("RGB", (730 * raster_scale, 1032 * raster_scale), "white").save(source)
    numbering = corrected_run / "outputs" / "page_001" / "numbering_final.json"
    staff = [100 * raster_scale, 100 * raster_scale, 500 * raster_scale, 160 * raster_scale]
    _write_json(
        numbering,
        {
            "pages": [
                {
                    "systems": [
                        {"staves": [{"bbox": staff}], "measures": [{"number": 7, "bbox": staff}]}
                    ]
                }
            ]
        },
    )

    summary = materialize_corrected_final_outputs(
        handoff_path=handoff_path, corrected_run_dir=corrected_run
    )

    label = summary["pages"][0]["row_labels"][0]
    assert label["label_font_size"] == expected_font
    assert label["placement"] == "primary_left_gutter"
    assert label["label_bbox"][2:] == [staff[0] - 2 * raster_scale, staff[1] - 2 * raster_scale]
    with fitz.open(summary["final_pdf"]) as pdf:
        assert (pdf[0].rect.width, pdf[0].rect.height) == tuple(page_points)


@pytest.mark.parametrize("resolution", [1, 2])
def test_staff_spacing_uses_repeated_staff_lines_across_wide_margins(resolution):
    image = Image.new("RGB", (800 * resolution, 600 * resolution), "white")
    draw = ImageDraw.Draw(image)
    # The first staff is a differently sized cue. It does not set the result.
    for top, gap in [(50, 6), (150, 10), (260, 10), (370, 10), (480, 10)]:
        for line in range(5):
            y = (top + gap * line) * resolution
            draw.line((200 * resolution, y, 560 * resolution, y), fill="black")
    assert _page_staff_spacing(image) == 10 * resolution


def test_final_pdf_uses_one_source_staff_scale_despite_bbox_and_page_outliers(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    handoff = json.loads(handoff_path.read_text())
    base = handoff["pages"][0]
    pages = []
    for number, gap in enumerate([5, 5, 9], 1):
        page_id = f"page_{number:03d}"
        image_path = handoff_path.parent / f"{page_id}.png"
        image = Image.new("RGB", (300, 400), "white")
        draw = ImageDraw.Draw(image)
        for top in (60, 170, 280):
            for line in range(5):
                draw.line((90, top + gap * line, 275, top + gap * line), fill="black")
        image.save(image_path)
        pages.append(
            {
                **base,
                "page_id": page_id,
                "page_size_points": [300, 400],
                "source_image": image_path.name,
            }
        )
        staff = [90, 170, 275, 204 + number * 5]
        _write_json(
            corrected_run / "outputs" / page_id / "numbering_final.json",
            {
                "pages": [
                    {
                        "systems": [
                            {
                                "staves": [{"bbox": staff}],
                                "measures": [{"number": 7, "bbox": staff}],
                            }
                        ]
                    }
                ]
            },
        )
    _write_json(handoff_path, {**handoff, "pages": pages})

    result = materialize_corrected_final_outputs(
        handoff_path=handoff_path, corrected_run_dir=corrected_run
    )

    # 5pt spacing is slightly under the 5.25pt reference: 8.57pt rounds to 9px here.
    assert result["label_staff_spacing_points"] == 5
    assert [page["row_labels"][0]["label_font_size"] for page in result["pages"]] == [9, 9, 9]


def _staff_pages_fixture(tmp_path, page_gaps, *, points=(300, 400)):
    """Pages with three printed staves of the given line gap; None is a text-free page."""
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    handoff = json.loads(handoff_path.read_text())
    base = handoff["pages"][0]
    pages = []
    for number, gap in enumerate(page_gaps, 1):
        page_id = f"page_{number:03d}"
        image = Image.new("RGB", (300, 400), "white")
        draw = ImageDraw.Draw(image)
        for top in (60, 170, 280) if gap else ():
            for line in range(5):
                draw.line((90, top + gap * line, 275, top + gap * line), fill="black")
        image.save(handoff_path.parent / f"{page_id}.png")
        pages.append(
            {
                **base,
                "page_id": page_id,
                "page_size_points": list(points),
                "source_image": f"{page_id}.png",
            }
        )
        staff = [90, 170, 275, 220]
        _write_json(
            corrected_run / "outputs" / page_id / "numbering_final.json",
            {
                "pages": [
                    {
                        "systems": [
                            {
                                "staves": [{"bbox": staff}],
                                "measures": [{"number": 7, "bbox": staff}],
                            }
                        ]
                    }
                ]
            },
        )
    _write_json(handoff_path, {**handoff, "pages": pages})
    return handoff_path, corrected_run


@pytest.mark.parametrize(
    ("page_gaps", "spacing", "font_points"),
    [
        ([None, 10], 10, 17.1),  # A cover does not veto the only music page.
        ([None, None, 10, 10], 10, 17.1),
        ([None, None, 10], None, 9),  # Under half of the pages can be measured.
        ([5, 10], None, 9),  # Two printed sizes without a majority.
    ],
)
def test_score_staff_spacing_basis_is_shared_by_raster_and_number_layer(
    tmp_path, page_gaps, spacing, font_points
):
    handoff, run = _staff_pages_fixture(tmp_path, page_gaps)

    result = materialize_corrected_final_outputs(handoff_path=handoff, corrected_run_dir=run)

    assert score_staff_spacing_points(handoff) == spacing
    assert result["label_staff_spacing_points"] == spacing
    assert result["label_size_basis"] == (
        "page_long_edge" if spacing is None else "printed_staff_spacing"
    )
    assert result["warnings"] == []
    assert {page["row_labels"][0]["label_font_size"] for page in result["pages"]} == {
        round(font_points)
    }
    assert {record["font_points"] for record in records_from_run(handoff, run)} == {font_points}


def test_small_staves_keep_one_legibility_floor_in_every_output(tmp_path):
    handoff, run = _staff_pages_fixture(tmp_path, [3, 3])
    result = materialize_corrected_final_outputs(handoff_path=handoff, corrected_run_dir=run)

    # Proportional sizing alone would give 9 * 3 / 5.25 = 5.1pt (1 raster px per point).
    assert result["label_size_basis"] == "printed_staff_spacing"
    assert {page["row_labels"][0]["label_font_size"] for page in result["pages"]} == {8}
    assert {record["font_points"] for record in records_from_run(handoff, run)} == {8}


def test_staff_spacing_is_unavailable_with_disagreeing_staves():
    image = Image.new("L", (700, 600), "white")
    draw = ImageDraw.Draw(image)
    for top, gap in [(50, 5), (150, 5), (260, 10), (390, 10)]:
        for line in range(5):
            draw.line((100, top + gap * line, 600, top + gap * line), fill="black")
    assert _page_staff_spacing(image) is None


def test_materialize_corrected_final_outputs_rejects_absolute_package_paths(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    payload = json.loads(handoff_path.read_text(encoding="utf-8"))
    payload["pages"][0]["source_image"] = str(tmp_path / "outside.png")
    handoff_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(CorrectedFinalOutputError, match="package-relative"):
        materialize_corrected_final_outputs(
            handoff_path=handoff_path,
            corrected_run_dir=corrected_run,
        )


def test_materialize_corrected_final_outputs_requires_corrected_numbering(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    (corrected_run / "outputs" / "page_001" / "numbering_final.json").unlink()

    with pytest.raises(CorrectedFinalOutputError, match="corrected numbering_final"):
        materialize_corrected_final_outputs(
            handoff_path=handoff_path,
            corrected_run_dir=corrected_run,
        )


def test_row_labels_use_one_physical_size_and_stay_near_printed_staff_line():
    image = Image.new("RGB", (1000, 1000), "white")
    pixels = np.asarray(image).copy()
    for top in (200, 600):
        for line in range(5):
            y = top + line * 12
            pixels[y : y + 2, 200:950] = 0
    # A note above the first staff inflates its detected bbox; the second is tight.
    pixels[120:130, 400:420] = 0
    records = [
        {
            "row_start_measure_number": 2,
            "row_bbox": [200, 120, 950, 400],
            "top_staff_bbox": [200, 120, 950, 250],
        },
        {
            "row_start_measure_number": 123,
            "row_bbox": [200, 600, 950, 800],
            "top_staff_bbox": [200, 598, 950, 650],
        },
    ]
    source = Image.fromarray(pixels)

    output = _draw_row_start_labels(source, records, pixels_per_point=2.0)

    assert {record["label_font_size"] for record in records} == {18}
    assert {record["label_anchor"] for record in records} == {"staff_lines"}
    assert {record["placement"] for record in records} == {"primary_left_gutter"}
    gaps = [top - record["label_bbox"][3] for record, top in zip(records, (200, 600), strict=True)]
    assert max(gaps) - min(gaps) <= 1
    assert all(0 < gap <= 8 for gap in gaps)
    assert all(record["label_bbox"][2] < 200 for record in records)
    # Clear-space placement must not paint over printed score ink.
    assert (np.asarray(output)[pixels.min(axis=2) == 0] == 0).all()


def test_row_label_moves_to_clear_space_without_erasing_score_ink():
    pixels = np.full((600, 600, 3), 255, dtype=np.uint8)
    for line in range(5):
        y = 300 + line * 12
        pixels[y : y + 2, 200:580] = 0
    pixels[270:298, 165:198] = 0  # Printed ink occupies the preferred slot.
    records = [
        {
            "row_start_measure_number": 7,
            "row_bbox": [200, 300, 580, 350],
            "top_staff_bbox": [200, 300, 580, 350],
        }
    ]

    output = _draw_row_start_labels(Image.fromarray(pixels), records, pixels_per_point=2.0)

    assert records[0]["placement"] == "nearby_clear_space"
    assert (np.asarray(output)[pixels.min(axis=2) == 0] == 0).all()


def test_row_label_without_clear_space_fails_instead_of_erasing_score_ink():
    # Ink covers the whole search area around the slot, but the rest of the page is blank.
    pixels = np.full((600, 600, 3), 255, dtype=np.uint8)
    pixels[180:350, :300] = 0
    source = Image.fromarray(pixels)
    records = [
        {
            "page_id": "page_001",
            "row_id": "row_001",
            "row_start_measure_number": 7,
            "row_bbox": [200, 300, 580, 350],
            "top_staff_bbox": [200, 300, 580, 350],
        }
    ]

    with pytest.raises(CorrectedFinalOutputError, match=r"page_001: no safe 9pt .* label 7"):
        _draw_row_start_labels(source, records, pixels_per_point=2.0)

    assert np.array_equal(np.asarray(source), pixels)


def test_row_label_can_use_clear_space_above_a_staff_flush_with_scan_edge():
    pixels = np.full((600, 600, 3), 255, dtype=np.uint8)
    for y in range(300, 360, 12):
        pixels[y : y + 2, :580] = 0
    pixels[200:300, :36] = 0  # Scan edge and print occupy the old search region.
    record = {
        "page_id": "page_001",
        "row_id": "row_003",
        "row_start_measure_number": 12,
        "row_bbox": [0, 300, 580, 350],
        "top_staff_bbox": [0, 300, 580, 350],
    }

    output = _draw_row_start_labels(Image.fromarray(pixels), [record], pixels_per_point=2.0)

    x0, y0, x1, y1 = record["label_bbox"]
    assert x0 >= 38
    assert y1 <= 296
    assert (np.asarray(output)[y0:y1, x0:x1] < 255).any()
    assert (np.asarray(output)[pixels.min(axis=2) == 0] == 0).all()


def test_materialize_corrected_final_outputs_writes_no_pdf_without_safe_label_placement(tmp_path):
    handoff_path, corrected_run = _setup_final_output_fixture(tmp_path)
    source_image = tmp_path / "original_run" / "review" / "pages" / "page_001" / "source.png"
    Image.new("RGB", (300, 200), "black").save(source_image)
    final_root = tmp_path / "final"

    with pytest.raises(CorrectedFinalOutputError, match="no safe"):
        materialize_corrected_final_outputs(
            handoff_path=handoff_path,
            corrected_run_dir=corrected_run,
            final_root=final_root,
            review_root=tmp_path / "review",
        )

    assert not list(final_root.glob("*.pdf"))


@pytest.mark.parametrize(
    ("number", "blocks"),
    [
        (53, [(100, 110, 370, 311)]),
        (285, [(140, 190, 370, 311)]),
        (1047, [(0, 245, 370, 311)]),
        (1075, [(0, 265, 200, 311), (210, 245, 370, 311)]),
    ],
)
def test_row_label_falls_back_outside_blocked_local_search(number, blocks):
    pixels = np.full((500, 600, 3), 255, dtype=np.uint8)
    for x0, y0, x1, y1 in blocks:
        pixels[y0:y1, x0:x1] = 0
    row = {
        "page_id": "page_001",
        "row_id": "row_004",
        "row_start_measure_number": number,
        "row_bbox": [230, 300, 580, 350],
        "top_staff_bbox": [230, 300, 580, 350],
    }

    output = _draw_row_start_labels(Image.fromarray(pixels), [row], pixels_per_point=2.0)

    x0, y0, x1, y1 = row["label_bbox"]
    assert row["label_font_size"] == 18
    assert x1 <= 226 or y1 <= 296
    assert (pixels[y0 - 2 : y1 + 2, x0 - 2 : x1 + 2] == 255).all()
    assert (np.asarray(output)[pixels.min(axis=2) == 0] == 0).all()
    assert (np.asarray(output)[y0:y1, x0:x1] < 255).any()


def test_360_dpi_row_label_can_use_clear_space_beyond_36_points():
    # A wide label on a 360 DPI scan needs an above-staff slot when the
    # existing number and scan marks occupy the left gutter.
    pixels = np.full((900, 1000, 3), 255, dtype=np.uint8)
    pixels[480:750, :320] = 0
    row = {
        "page_id": "page_025",
        "row_id": "row_005",
        "row_start_measure_number": 1090,
        "row_bbox": [191, 700, 900, 820],
        "top_staff_bbox": [191, 700, 900, 820],
    }

    _draw_row_start_labels(Image.fromarray(pixels), [row], pixels_per_point=5.0)

    assert row["label_font_size"] == 45
    assert row["label_bbox"][3] <= 476


def test_nearby_glyph_can_fit_between_dots_without_changing_source_ink():
    pixels = np.full((500, 700, 3), 255, dtype=np.uint8)
    for y in range(180, 335, 20):
        pixels[y, 125:345:20] = 0
    pixels[294:330, 300:302] = 0  # Connected print near the staff start.
    row = {
        "page_id": "page_001",
        "row_id": "row_005",
        "row_start_measure_number": 53,
        "row_bbox": [300, 300, 680, 355],
        "top_staff_bbox": [300, 300, 680, 355],
    }

    output = _draw_row_start_labels(Image.fromarray(pixels), [row], pixels_per_point=300 / 72)

    assert row["placement"] == "nearby_clear_glyph"
    x0, y0, x1, y1 = row["label_bbox"]
    assert abs(300 - y1) <= 15
    assert x1 <= 297  # Preserve clearance from the connected print.
    assert (pixels[y0:y1, x0:x1] == 0).any()
    changed = (np.asarray(output) != pixels).any(axis=2)
    assert changed.any()
    assert (pixels[changed] == 255).all()
