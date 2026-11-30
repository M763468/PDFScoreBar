"""#564: measure corrections follow the layout that barline corrections produce."""

import hashlib
import json
import threading
from http.client import HTTPConnection

import cv2
import fitz
import numpy as np
import pytest

from src.pipeline.review.apply_corrections import (
    _rebuild_phase_a_numbering,
    apply_corrections_and_rerun,
)
from src.pipeline.review.correction_targets import (
    CorrectionConflictError,
    map_movement_boundaries,
    map_systems,
    parse_target,
    resolve_page_corrections,
)
from src.pipeline.review.manual_correction_handoff import canonicalize_manual_correction_outputs
from src.pipeline.steps.manual_corrections import merge_measure_overrides
from tools.review_correction.application import (
    CorrectionApplication,
    describe_page_structure,
    find_correction_conflicts,
    preview_numbering,
)
from tools.review_correction.resume import create_session
from tools.review_correction.server import ReviewPackage, create_server

# --- resolver -------------------------------------------------------------------------


def _payload(*systems):
    return {
        "pages": [
            {
                "systems": [
                    {
                        "staves": [{"bbox": [0, top, 400, top + 40]}],
                        "measures": [
                            {"number": 1, "bbox": [x1, top, x2, top + 40]} for x1, x2 in spans
                        ],
                    }
                    for top, spans in systems
                ]
            }
        ]
    }


SOURCE = _payload((100, [(0, 98), (102, 298), (302, 398)]))
SPLIT = _payload((100, [(0, 98), (102, 188), (192, 298), (302, 398)]))
MERGED = _payload((100, [(0, 298), (302, 398)]))


def _rest(span, *, measure=None, target=None, system=0, op="set_measure_span", page=0):
    item = {"op": op, "page": page}
    if target is None:
        item.update(system=system, measure=measure)
    else:
        item["target"] = target
    item["reason"] = "review"
    if op == "set_measure_span":
        item["measure_span"] = span
    return item


def _target(payload, measure, system=0):
    bbox = payload["pages"][0]["systems"][system]["measures"][measure]["bbox"]
    return {"bbox": list(bbox), "system": system, "measure": measure}


def _resolve(corrected, mmr=(), *, changed=True, legacy=None, measure_items=()):
    if legacy is None:
        legacy = merge_measure_overrides(
            {
                "correction_type": "mmr_measure_span",
                "items": [item for item in mmr if "target" not in item],
            }
        )["measure_overrides"]
    return resolve_page_corrections(
        page_index=0,
        page_number=6,
        source_base=SOURCE,
        corrected_base=corrected,
        unit_sizes=[10.0] * len(corrected["pages"][0]["systems"]),
        structure_changed=changed,
        legacy_overrides=legacy,
        user_items={"mmr_measure_span": list(mmr), "measure_construction": list(measure_items)},
    )


def test_split_measure_is_a_conflict_and_is_applied_to_neither_part():
    result = _resolve(SPLIT, [_rest(8, measure=1)])

    assert result["overrides"] == []
    assert result["targets"]["mmr_measure_span"] == [None]
    [conflict] = result["conflicts"]
    assert conflict["kind"] == "split"
    assert conflict["page_number"] == 6
    assert conflict["location"] == {"system": 0, "measure": 1}
    assert [item["measure"] for item in conflict["candidates"]] == [1, 2]
    assert str(CorrectionConflictError(result["conflicts"])) == (
        "Resolve conflicting corrections in the review screen: page 6, system 1, measures 2-3"
    )


def test_split_with_a_narrow_second_part_is_still_a_conflict():
    # The surviving part keeps 90% of the width: overlap alone would call it unchanged.
    corrected = _payload((100, [(0, 98), (102, 276), (280, 298), (302, 398)]))
    result = _resolve(corrected, [_rest(8, measure=1)])

    assert result["overrides"] == []
    assert result["conflicts"][0]["kind"] == "split"


def test_conflicts_name_the_measures_as_labelled_on_the_corrected_layout():
    # A split before it moved the later measures: report the joined box by its new number.
    corrected = _payload((100, [(0, 48), (52, 98), (102, 398)]))
    result = _resolve(corrected, [_rest(2, measure=1)])

    assert result["conflicts"][0]["location"] == {"system": 0, "measure": 1}
    assert str(CorrectionConflictError(result["conflicts"])).endswith("page 6, system 1, measure 3")
    nowhere = _resolve(corrected, [_rest(2, measure=9)])
    assert str(CorrectionConflictError(nowhere["conflicts"])).endswith(
        "page 6, system 1, measure 10"
    )


def test_unaffected_measures_follow_their_new_positions():
    result = _resolve(SPLIT, [_rest(3, measure=0), _rest(4, measure=2)])

    assert result["conflicts"] == []
    assert [(item["measure"], item["skip"]) for item in result["overrides"]] == [(0, 2), (3, 3)]
    assert result["targets"]["mmr_measure_span"] == [
        {"system": 0, "measure": 0},
        {"system": 0, "measure": 3},
    ]


def test_merged_measure_needs_a_decision_for_each_correction():
    result = _resolve(MERGED, [_rest(2, measure=0), _rest(5, measure=1)])

    assert result["overrides"] == []
    assert [item["kind"] for item in result["conflicts"]] == ["merged", "merged"]
    assert [item["candidates"][0]["measure"] for item in result["conflicts"]] == [0, 0]


def test_edge_moves_within_one_staff_space_keep_the_measure():
    near = _payload((100, [(0, 98), (110, 298), (302, 398)]))
    far = _payload((100, [(0, 98), (114, 298), (302, 398)]))

    assert _resolve(near, [_rest(8, measure=1)])["conflicts"] == []
    assert _resolve(far, [_rest(8, measure=1)])["conflicts"][0]["kind"] == "changed"


def test_corrected_target_resolves_and_returns_as_a_conflict_after_undo():
    item = _rest(8, target=_target(SPLIT, 2))
    resolved = _resolve(SPLIT, [item])

    assert resolved["conflicts"] == []
    assert resolved["overrides"] == [
        {
            "page": 0,
            "system": 0,
            "measure": 2,
            "skip": 7,
            "comment": "review",
            "source": "manual:mmr_measure_span",
        }
    ]
    undone = _resolve(SOURCE, [item], changed=False)
    assert undone["overrides"] == []
    assert undone["conflicts"][0]["kind"] == "merged"
    # The saved item is untouched, so redoing the barline change restores it.
    assert _resolve(SPLIT, [item])["overrides"] == resolved["overrides"]


def test_suppression_on_a_corrected_measure_neutralizes_recognition():
    item = _rest(None, target=_target(SPLIT, 1), op="suppress")

    [override] = _resolve(SPLIT, [item])["overrides"]
    assert (override["measure"], override["skip"]) == (1, 0)


def test_two_review_items_for_one_measure_are_not_silently_ordered():
    items = [_rest(3, measure=0), _rest(9, target=_target(SPLIT, 0))]
    result = _resolve(SPLIT, items)

    assert result["overrides"] == []
    assert [item["kind"] for item in result["conflicts"]] == ["duplicate", "duplicate"]
    assert result["targets"]["mmr_measure_span"] == [None, None]


def test_review_target_replaces_a_carried_configuration_override():
    result = _resolve(
        SPLIT,
        [_rest(9, target=_target(SPLIT, 0))],
        legacy=[{"page": 0, "system": 0, "measure": 0, "skip": 1}],
    )

    assert result["conflicts"] == []
    assert [(item["measure"], item["skip"]) for item in result["overrides"]] == [(0, 8)]


def test_carried_override_on_a_split_measure_is_reported_without_a_review_item():
    result = _resolve(SPLIT, [], legacy=[{"page": 0, "system": 0, "measure": 1, "skip": 1}])

    assert result["overrides"] == []
    assert result["conflicts"][0]["kind"] == "carried"
    assert result["conflicts"][0]["item"] is None


def test_force_measure_stays_unsupported_with_barline_changes():
    item = {"op": "force_measure", "page": 0, "system": 0, "interval": 2}
    override = {"page": 0, "system": 0, "measure": 2, "force_measure": True}

    changed = _resolve(SPLIT, legacy=[override], measure_items=[item])
    assert changed["overrides"] == []
    assert changed["conflicts"][0]["kind"] == "force_measure"
    assert changed["conflicts"][0]["item"] == item
    unchanged = _resolve(SOURCE, changed=False, legacy=[override], measure_items=[item])
    assert unchanged["overrides"] == [override] and unchanged["conflicts"] == []


def test_pages_without_barline_changes_pass_original_overrides_through():
    legacy = [
        {"page": 0, "system": 0, "measure": 1, "skip": 7},
        {"page": 0, "system": 9, "measure": 9, "skip": 1},
    ]
    result = _resolve(SOURCE, changed=False, legacy=legacy)

    assert result["overrides"] == legacy and result["conflicts"] == []


def test_a_new_system_moves_movement_boundaries_with_their_music():
    source = _payload((100, [(0, 398)]), (300, [(0, 398)]))
    corrected = _payload((100, [(0, 398)]), (200, [(0, 398)]), (300, [(0, 398)]))
    boundary = {"page": 0, "system": 1, "reset_number": 1}

    assert map_systems(source, corrected) == {0: 0, 1: 2}
    mapped, conflicts = map_movement_boundaries(
        [boundary],
        page_index=0,
        page_number=1,
        source_base=source,
        corrected_base=corrected,
        structure_changed=True,
    )
    assert mapped == [{**boundary, "system": 2}] and conflicts == []
    joined = _payload((100, [(0, 398)]))
    joined["pages"][0]["systems"][0]["staves"].append({"bbox": [0, 300, 400, 340]})
    mapped, conflicts = map_movement_boundaries(
        [boundary],
        page_index=0,
        page_number=1,
        source_base=source,
        corrected_base=joined,
        structure_changed=True,
    )
    assert mapped == [] and conflicts[0]["kind"] == "movement_boundary"


@pytest.mark.parametrize(
    "change",
    [
        {"system": 0},
        {"measure": 0},
        {"op": "force_measure"},
        {"measure_span": 0},
        {"page": "0"},
        {"target": {"bbox": [0, 0, 0, 10], "system": 0, "measure": 0}},
        {"target": {"bbox": [0, 0, 10, 10], "system": -1, "measure": 0}},
        {"target": {"bbox": [0, 0, 10], "system": 0, "measure": 0}},
    ],
)
def test_malformed_or_mixed_targets_are_rejected(change):
    item = {**_rest(8, target=_target(SPLIT, 0)), **change}
    with pytest.raises(ValueError):
        parse_target(item)


def test_consumers_without_the_corrected_layout_reject_targets_instead_of_dropping(tmp_path):
    items = [_rest(8, target=_target(SPLIT, 2)), _rest(2, measure=0)]
    path = tmp_path / "mmr_measure_spans.json"
    path.write_text(
        json.dumps({"correction_type": "mmr_measure_span", "items": items}), encoding="utf-8"
    )
    staging = {"mmr_measure_span": [path]}

    with pytest.raises(ValueError, match="corrected measure"):
        canonicalize_manual_correction_outputs(tmp_path / "a", staging_paths=staging)
    outputs = canonicalize_manual_correction_outputs(
        tmp_path / "b", staging_paths=staging, defer_targets=True
    )
    canonical = json.loads(outputs["measure_overrides"].read_text(encoding="utf-8"))
    assert [item["measure"] for item in canonical["measure_overrides"]] == [0]


# --- real layout rebuild, review backend and final output -----------------------------

WIDTH, HEIGHT = 1000, 600
STAFF_TOPS = (100, 340)
BARS = {100: [100, 300, 700, 900], 340: [100, 400, 650, 900]}


def _bar(x, top):
    return [x, top, x + 4, top + 41]


def _write_job(root):
    """A two-page review package built by the production layout code."""
    review = root / "review"
    source_run = root / "run"
    mask = np.zeros((HEIGHT, WIDTH), np.uint8)
    image = np.full((HEIGHT, WIDTH, 3), 255, np.uint8)
    barlines = []
    for top in STAFF_TOPS:
        for line in range(5):
            mask[top + line * 10 : top + line * 10 + 2, 100:904] = 255
            image[top + line * 10 : top + line * 10 + 2, 100:904] = 0
        for x in BARS[top]:
            barlines.append(_bar(x, top))
            image[top : top + 41, x : x + 4] = 0
    pages = []
    manifest_pages = []
    document = fitz.open()
    for number in (1, 2):
        page_id = f"page_{number:03d}"
        folder = review / "pages" / page_id
        folder.mkdir(parents=True)
        cv2.imwrite(str(folder / "source.png"), image)
        mask_path = source_run / "masks" / f"{page_id}_staff_mask.png"
        mask_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(mask_path), mask)
        base = _rebuild_phase_a_numbering(
            page_id=page_id,
            page_number=number,
            source_image=folder / "source.png",
            staff_mask=mask_path,
            reviewed_barlines=barlines,
            current_barline_overrides=[],
            page_index=number - 1,
            force_single_system=False,
        )[0]
        (folder / "numbering_final.json").write_text(json.dumps(base), encoding="utf-8")
        intermediate = source_run / "intermediate" / page_id
        intermediate.mkdir(parents=True)
        (intermediate / "numbering_base.json").write_text(json.dumps(base), encoding="utf-8")
        (folder / "barlines_review.json").write_text(json.dumps(barlines), encoding="utf-8")
        (folder / "mmr_overrides.json").write_text('{"measure_overrides": []}', encoding="utf-8")
        pages.append(
            {
                "page_id": page_id,
                "page_number": number,
                "source_image": f"pages/{page_id}/source.png",
                "numbering_final": f"pages/{page_id}/numbering_final.json",
                "barlines_review": f"pages/{page_id}/barlines_review.json",
                "mmr_overrides": f"pages/{page_id}/mmr_overrides.json",
                "correction_output": "corrections",
                "page_size_points": [WIDTH / 2, HEIGHT / 2],
            }
        )
        pdf_page = document.new_page(width=WIDTH / 2, height=HEIGHT / 2)
        pdf_page.insert_image(pdf_page.rect, filename=str(folder / "source.png"))
        manifest_pages.append({"page_id": page_id, "staff_mask": str(mask_path)})
    pdf = source_run / "source.pdf"
    document.save(pdf)
    document.close()
    for index, page in enumerate(manifest_pages):
        page["source_reference"] = {
            "source_page": index,
            "source_document": {
                "path": str(pdf),
                "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            },
        }
    (source_run / "manifest.json").write_text(
        json.dumps({"config": {"steps": {"mmr_overrides": False}}, "pages": manifest_pages}),
        encoding="utf-8",
    )
    handoff = review / "manual_correction_input.json"
    handoff.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_manifest": "../run/manifest.json",
                "output_name": "score",
                "pages": pages,
            }
        ),
        encoding="utf-8",
    )
    return handoff, pdf


@pytest.fixture
def job(tmp_path):
    handoff, pdf = _write_job(tmp_path / "job")
    return ReviewPackage(handoff), pdf


ADD_BAR = {"op": "add_barline", "page": 0, "bbox": _bar(500, 100), "reason": "missed"}


def _measures(view, system=0):
    return [item["bbox"] for item in view["measures"] if item["system"] == system]


def _starts(preview, page=0):
    return [item["first_measure_number"] for item in preview["pages"][page]["systems"]]


def _view(package, page=0):
    items = {}
    for kind in ("mmr_measure_span", "measure_construction"):
        path = package.output(page, kind)
        saved = json.loads(path.read_text())["items"] if path.is_file() else []
        items[kind] = [item for item in saved if item["page"] == page]
    return describe_page_structure(package.handoff_path, page, items, package.structure_cache)


def _anchor(view, measure, system=0):
    return {"bbox": _measures(view, system)[measure], "system": system, "measure": measure}


def _snapshot(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_added_barline_splits_the_box_and_the_new_box_takes_the_rest_count(job):
    package, _ = job
    handoff = package.handoff_path
    # The reported order: a rest count on the undivided interval, then the missed barline.
    package.record_correction(0, "mmr_measure_span", [_rest(8, measure=1)])
    package.record_correction(0, "barline_construction", [ADD_BAR])

    before = _snapshot(package.root)
    view = _view(package)
    assert _snapshot(package.root) == before, "the layout view is read-only"
    assert view["structure_changed"]
    assert len(_measures(view)) == 4 and ADD_BAR["bbox"] in view["barlines"]
    [conflict] = view["conflicts"]
    assert (conflict["kind"], conflict["location"]) == ("split", {"system": 0, "measure": 1})
    assert [item["bbox"] for item in conflict["candidates"]] == _measures(view)[1:3]
    # Preview and generation stop with the same decision, and nothing is generated.
    preview = preview_numbering(handoff)
    assert preview["status"] == "blocked" and preview["conflicts"] == view["conflicts"]
    assert find_correction_conflicts(handoff) == view["conflicts"]
    with pytest.raises(CorrectionConflictError, match="page 1, system 1, measures 2-3"):
        apply_corrections_and_rerun(handoff, run_id="blocked", output_root=package.root / "runs")
    assert not list((package.root / "runs").rglob("*_score_numbered.pdf"))

    # The reviewer chooses the left part, as a corrected-layout target.
    package.record_correction(0, "mmr_measure_span", [_rest(8, target=_anchor(view, 1))])
    resolved = _view(package)
    assert resolved["conflicts"] == []
    assert resolved["targets"]["mmr_measure_span"] == [{"system": 0, "measure": 1}]
    preview = preview_numbering(handoff)
    assert preview["status"] == "provisional"
    assert _starts(preview) == [1, 12] and _starts(preview, 1) == [15, 18]
    page_measures = preview["pages"][0]["measures"]
    assert [item["bbox"] for item in page_measures] == [
        item["bbox"] for item in resolved["measures"]
    ], "preview numbers exactly the displayed boxes"
    assert [item["span"] for item in page_measures] == [1, 8, 1, 1, 1, 1, 1]

    run = apply_corrections_and_rerun(
        handoff,
        run_id="corrected",
        output_root=package.root / "runs",
        overwrite=True,
        generate_final_pdf=True,
    )
    final = json.loads((run / "outputs/page_001/numbering_final.json").read_text())
    systems = final["pages"][0]["systems"]
    assert [m["bbox"] for s in systems for m in s["measures"]] == [
        item["bbox"] for item in resolved["measures"]
    ]
    assert [[m["number"] for m in s["measures"]] for s in systems] == [[1, 2, 10, 11], [12, 13, 14]]
    summary = json.loads((run / "review/corrected_final_summary.json").read_text())
    # Row-start number 1 is intentionally not drawn.
    assert [
        [row["row_start_measure_number"] for row in page["row_labels"]] for page in summary["pages"]
    ] == [
        [12],
        [15, 18],
    ]
    with fitz.open(next((run / "final").glob("*_score_numbered.pdf"))) as output:
        assert [tuple(page.rect) for page in output] == [(0, 0, 500, 300)] * 2


def test_removing_and_restoring_barlines_updates_layout_without_rewriting_items(job):
    package, _ = job
    handoff = package.handoff_path
    original = _view(package)
    assert not original["structure_changed"] and len(_measures(original)) == 3
    later_page = preview_numbering(handoff)["pages"][1]["measures"]

    package.record_correction(0, "barline_construction", [ADD_BAR])
    view = _view(package)
    recorded = [_rest(5, target=_anchor(view, 2)), _rest(2, target=_anchor(view, 0, system=1))]
    package.record_correction(0, "mmr_measure_span", recorded)
    assert _starts(preview_numbering(handoff)) == [1, 9]

    # Undo the barline change: the item on the removed part needs a decision; the other
    # keeps applying to its unchanged measure.
    package.record_correction(0, "barline_construction", [])
    undone = _view(package)
    assert undone["measures"] == original["measures"]
    assert [item["kind"] for item in undone["conflicts"]] == ["merged"]
    assert undone["targets"]["mmr_measure_span"] == [None, {"system": 1, "measure": 0}]
    assert preview_numbering(handoff)["status"] == "blocked"
    assert find_correction_conflicts(handoff) == undone["conflicts"]
    saved = json.loads(package.output(0, "mmr_measure_span").read_text())["items"]
    assert saved == recorded

    # Redo: the same saved item applies again without any new input.
    package.record_correction(0, "barline_construction", [ADD_BAR])
    assert _view(package)["conflicts"] == []
    redone = preview_numbering(handoff)
    assert _starts(redone) == [1, 9]
    # The following page changes only by the measures added before it.
    assert [item["bbox"] for item in redone["pages"][1]["measures"]] == [
        item["bbox"] for item in later_page
    ]
    assert [item["number"] for item in redone["pages"][1]["measures"]] == [
        item["number"] + 1 + 4 + 1 for item in later_page
    ]

    # Removing a printed barline joins measures and asks about corrections on them.
    package.record_correction(0, "mmr_measure_span", [_rest(3, measure=1)])
    package.record_correction(
        0,
        "barline_construction",
        [{"op": "remove_barline", "page": 0, "bbox": _bar(700, 100)}],
    )
    merged = _view(package)
    assert len(_measures(merged)) == 2
    assert [item["kind"] for item in merged["conflicts"]] == ["merged"]


def test_history_checkpoint_resume_and_apply_keep_corrected_targets(job):
    package, pdf = job
    package.record_correction(0, "barline_construction", [ADD_BAR])
    item = _rest(8, target=_anchor(_view(package), 1))
    saved = package.record_correction(0, "mmr_measure_span", [item])
    checkpoint = package.history.get(saved["checkpoint_id"])
    assert checkpoint["schema_version"] == 3

    with package.history.transaction():
        session = create_session(package, saved["checkpoint_id"], pdf.read_bytes())
    resumed = ReviewPackage(
        package.root / "resumed_sessions" / session / "review" / "manual_correction_input.json"
    )
    assert _view(resumed) == _view(package)
    assert json.loads(resumed.output(0, "mmr_measure_span").read_text())["items"] == [item]
    assert preview_numbering(resumed.handoff_path) == preview_numbering(package.handoff_path)

    application = CorrectionApplication(package, package.handoff_path)
    application.start()
    application.thread.join(timeout=60)
    state = package.state.snapshot()["package"]
    assert state["last_application"]["status"] == "succeeded", state["last_application"]
    assert state["current_result"]["identity_version"] == 3
    run = application.result().parents[1]
    applied = json.loads((run / "review/applied_measure_overrides.json").read_text())
    assert [(i["system"], i["measure"], i["skip"]) for i in applied["measure_overrides"]] == [
        (0, 1, 7)
    ]


def test_original_format_items_keep_working_beside_a_barline_change(job):
    package, _ = job
    legacy = [_rest(4, measure=2), _rest(2, measure=0, system=1)]
    package.record_correction(0, "mmr_measure_span", legacy)
    before = preview_numbering(package.handoff_path)
    assert _starts(before) == [1, 7]

    package.record_correction(0, "barline_construction", [ADD_BAR])
    view = _view(package)
    assert view["conflicts"] == []
    assert view["targets"]["mmr_measure_span"] == [
        {"system": 0, "measure": 3},
        {"system": 1, "measure": 0},
    ]
    assert _starts(preview_numbering(package.handoff_path)) == [1, 8]


def test_movement_boundary_stays_before_its_system_across_a_barline_change(job):
    package, _ = job
    package.record_correction(
        0,
        "movement_boundary",
        [
            {
                "op": "boundary",
                "page": 0,
                "system": 1,
                "reason": "new movement",
                "evidence_candidate_id": None,
                "review_kind": "manual_boundary",
            }
        ],
    )
    package.record_correction(0, "barline_construction", [ADD_BAR])

    view = _view(package)
    assert view["conflicts"] == []
    assert [item["source_system"] for item in view["measures"]] == [0] * 4 + [1] * 3
    assert _starts(preview_numbering(package.handoff_path)) == [1, 1]


def test_review_server_serves_the_layout_and_blocks_generation(job):
    package, _ = job
    package.record_correction(0, "mmr_measure_span", [_rest(8, measure=1)])
    package.record_correction(0, "barline_construction", [ADD_BAR])
    server = create_server(package.handoff_path, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(path, body):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data) if response.status == 200 else data

    try:
        saved = json.loads(package.output(0, "mmr_measure_span").read_text())["items"]
        status, view = post("/api/structure", {"page": 0, "items": {"mmr_measure_span": saved}})
        assert status == 200 and view["structure_changed"]
        assert view["targets"]["mmr_measure_span"] == [None]
        # Unsaved items resolve against the same saved barline corrections.
        draft = _rest(8, target=_anchor(view, 2))
        status, drafted = post(
            "/api/structure", {"page": 0, "items": {"mmr_measure_span": [draft]}}
        )
        assert status == 200 and drafted["conflicts"] == []
        assert drafted["targets"]["mmr_measure_span"] == [{"system": 0, "measure": 2}]
        status, blocked = post("/api/apply", {})
        assert status == 200 and blocked["status"] == "blocked"
        assert blocked["conflicts"][0]["page_number"] == 1
        assert not (package.root / "application_runs" / "attempt_0001").exists()
        status, preview = post("/api/preview_numbering", {})
        assert status == 200 and preview["status"] == "blocked"

        assert post("/api/structure", {"page": 7})[0] == 400
        assert post("/api/structure", {"page": "0"})[0] == 400
        assert post("/api/structure", {"page": 0, "path": "/outside"})[0] == 400
        assert post("/api/structure", {"page": 0, "items": {"barline_construction": []}})[0] == 400
        bad = {**draft, "system": 0}
        for kind, items in (("mmr_measure_span", [bad]), ("barline_construction", [draft])):
            status, _ = post("/api/save", {"page": 0, "correction_type": kind, "items": items})
            assert status == 400
        assert json.loads(package.output(0, "mmr_measure_span").read_text())["items"] == saved
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
