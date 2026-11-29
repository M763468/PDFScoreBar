"""Identify which measure a saved correction targets after barline corrections (#564).

Two coordinate namespaces exist and never share fields:

- ``system``/``measure`` (``interval`` for ``force_measure``) address the *source*
  structure, the numbering the review package was created with.
- ``target`` addresses a measure of a *corrected* structure by its box in source page
  pixels. Its ``system``/``measure`` are the positions shown when it was recorded; they
  only describe the item to a reviewer and never select a measure.

A correction follows a measure only while that measure keeps both of its edges. A split,
merge or other change is returned as a conflict for the reviewer: nothing is moved to a
guessed measure and nothing is dropped. Saved items are never rewritten here, so undoing a
barline change restores their targets.

This module needs no image or inference runtime.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Dict, List, Mapping, Optional, Sequence

TARGET_FIELD = "target"
MMR_TYPE = "mmr_measure_span"
MEASURE_TYPE = "measure_construction"
BARLINE_TYPE = "barline_construction"
MOVEMENT_TYPE = "movement_boundary"
# Two boxes describe the same row when their vertical extents mostly coincide. A staff
# that joins or leaves a system changes the measure it belongs to.
SAME_ROW_MIN_IOU = 0.5
# Numbering creates a measure only from intervals at least one staff space wide
# (MeasureNumberer.MIN_MEASURE_WIDTH_UNITS), so a split always moves an edge further.
EDGE_TOLERANCE_UNITS = 1.0

Key = tuple[int, int]


class CorrectionConflictError(ValueError):
    """Saved corrections cannot be applied to the corrected structure without a decision."""

    def __init__(self, conflicts: List[Dict[str, Any]]):
        self.conflicts = conflicts
        super().__init__(conflict_summary(conflicts))


def conflict_summary(conflicts: Sequence[Mapping[str, Any]]) -> str:
    """One path-free ASCII line naming the first conflict in on-screen numbers."""
    if not conflicts:
        return "Resolve conflicting corrections in the review screen"
    first = conflicts[0]
    where = f"page {first['page_number']}"
    system, start, end = conflict_position(first)
    if system is not None:
        where += f", system {system + 1}"
    if start is not None:
        where += f", measure {start + 1}" if start == end else f", measures {start + 1}-{end + 1}"
    if first.get("kind") == "movement_boundary":
        where += " (movement boundary)"
    more = f" and {len(conflicts) - 1} more" if len(conflicts) > 1 else ""
    return f"Resolve conflicting corrections in the review screen: {where}{more}"


def conflict_position(
    conflict: Mapping[str, Any],
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Zero-based system and measure range a reviewer should look at.

    The affected measures of the displayed layout when known, matching the labels on the
    score; otherwise the position the correction was recorded at. The review screen uses the
    same rule.
    """
    candidates = conflict.get("candidates") or []
    if candidates and len({item["system"] for item in candidates}) == 1:
        measures = [item["measure"] for item in candidates]
        return candidates[0]["system"], min(measures), max(measures)
    location = conflict.get("location") or {}
    return location.get("system"), location.get("measure"), location.get("measure")


def is_anchored(item: Any) -> bool:
    return isinstance(item, dict) and TARGET_FIELD in item


def _index(value: Any) -> bool:
    return type(value) is int and value >= 0


def parse_target(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate a corrected-structure correction item and return its target."""
    target = item.get(TARGET_FIELD)
    bbox = target.get("bbox") if isinstance(target, dict) else None
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or any(type(value) is not int for value in bbox)
        or bbox[2] <= bbox[0]
        or bbox[3] <= bbox[1]
        or not _index(target.get("system"))
        or not _index(target.get("measure"))
    ):
        raise ValueError("A correction target requires a measure box and its position")
    if "system" in item or "measure" in item:
        raise ValueError("A correction cannot address both original and corrected measures")
    if not _index(item.get("page")):
        raise ValueError("A correction target requires a page")
    if item.get("op") not in {"set_measure_span", "suppress"}:
        raise ValueError("Unsupported operation for a correction target")
    if item["op"] == "set_measure_span":
        span = item.get("measure_span")
        if isinstance(span, bool) or not str(span).isdigit() or int(span) < 1:
            raise ValueError("A rest measure count must be 1 or more")
    return target


def _span(a: Sequence[int], b: Sequence[int], axis: int) -> int:
    return max(0, min(a[axis + 2], b[axis + 2]) - max(a[axis], b[axis]))


def _same_row(a: Sequence[int], b: Sequence[int]) -> bool:
    overlap = _span(a, b, 1)
    union = (a[3] - a[1]) + (b[3] - b[1]) - overlap
    return union > 0 and overlap / union >= SAME_ROW_MIN_IOU


def measure_boxes(
    payload: Mapping[str, Any], unit_sizes: Optional[Sequence[float]] = None
) -> List[Dict[str, Any]]:
    """Measures of a one-page numbering payload with their matching tolerance."""
    pages = payload.get("pages")
    page = pages[0] if isinstance(pages, list) and pages else payload
    result = []
    for system_index, system in enumerate(page.get("systems", [])):
        tolerance = (
            float(unit_sizes[system_index]) * EDGE_TOLERANCE_UNITS
            if unit_sizes is not None and system_index < len(unit_sizes)
            else 0.0
        )
        for measure_index, measure in enumerate(system.get("measures", [])):
            bbox = measure.get("bbox") if isinstance(measure, dict) else None
            if not isinstance(bbox, list) or len(bbox) != 4:
                continue
            result.append(
                {
                    "system": system_index,
                    "measure": measure_index,
                    "bbox": [int(value) for value in bbox],
                    "tolerance": tolerance,
                }
            )
    return result


def _system_extents(payload: Mapping[str, Any]) -> List[List[int]]:
    pages = payload.get("pages")
    page = pages[0] if isinstance(pages, list) and pages else payload
    extents = []
    for system in page.get("systems", []):
        boxes = [item["bbox"] for item in system.get("staves", []) if "bbox" in item]
        boxes = boxes or [item["bbox"] for item in system.get("measures", []) if "bbox" in item]
        extents.append(
            [
                min(box[0] for box in boxes),
                min(box[1] for box in boxes),
                max(box[2] for box in boxes),
                max(box[3] for box in boxes),
            ]
            if boxes
            else [0, 0, 0, 0]
        )
    return extents


def map_systems(
    source_payload: Mapping[str, Any], corrected_payload: Mapping[str, Any]
) -> Dict[int, Optional[int]]:
    """Source system index -> the one corrected system covering the same row, else None."""
    corrected = _system_extents(corrected_payload)
    mapping: Dict[int, Optional[int]] = {}
    for index, extent in enumerate(_system_extents(source_payload)):
        rows = [other for other, box in enumerate(corrected) if _same_row(extent, box)]
        mapping[index] = rows[0] if len(rows) == 1 else None
    claimed = [value for value in mapping.values() if value is not None]
    return {
        index: value if value is None or claimed.count(value) == 1 else None
        for index, value in mapping.items()
    }


def match_measure(
    anchor: Sequence[int], boxes: Sequence[Mapping[str, Any]]
) -> tuple[Optional[Key], str, List[Dict[str, Any]]]:
    """Return ``(key, "same", [])`` or ``(None, reason, candidates)`` for an anchor box."""
    same = [
        box
        for box in boxes
        if _same_row(anchor, box["bbox"])
        and abs(anchor[0] - box["bbox"][0]) <= box["tolerance"]
        and abs(anchor[2] - box["bbox"][2]) <= box["tolerance"]
    ]
    if len(same) == 1:
        return (same[0]["system"], same[0]["measure"]), "same", []
    candidates = [
        box
        for box in boxes
        if _span(anchor, box["bbox"], 1) * 2
        > min(anchor[3] - anchor[1], box["bbox"][3] - box["bbox"][1])
        and _span(anchor, box["bbox"], 0) > box["tolerance"] / 2
    ]
    if not candidates:
        reason = "missing"
    elif len(candidates) > 1:
        reason = "split"
    elif (
        candidates[0]["bbox"][2] - candidates[0]["bbox"][0]
        > anchor[2] - anchor[0] + candidates[0]["tolerance"]
    ):
        reason = "merged"
    else:
        reason = "changed"
    return (
        None,
        reason,
        [{name: box[name] for name in ("system", "measure", "bbox")} for box in candidates],
    )


def _anchored_override(item: Mapping[str, Any], page_index: int, key: Key) -> Dict[str, Any]:
    suppress = item["op"] == "suppress"
    override: Dict[str, Any] = {
        "page": page_index,
        "system": key[0],
        "measure": key[1],
        "skip": 0 if suppress else int(item["measure_span"]) - 1,
        "comment": str(
            item.get("comment")
            or item.get("reason")
            or (
                "manual MMR suppression"
                if suppress
                else f"manual MMR measure_span={int(item['measure_span'])}"
            )
        ),
        "source": "manual:mmr_measure_span_suppress" if suppress else "manual:mmr_measure_span",
    }
    if not suppress and item.get("set_number") is not None:
        override["set_number"] = int(item["set_number"])
    return override


def resolve_page_corrections(
    *,
    page_index: int,
    page_number: int,
    source_base: Mapping[str, Any],
    corrected_base: Mapping[str, Any],
    unit_sizes: Optional[Sequence[float]],
    structure_changed: bool,
    legacy_overrides: Sequence[Mapping[str, Any]],
    user_items: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Express one page's measure corrections in the corrected structure.

    ``legacy_overrides`` are the canonical source-namespace overrides of this page
    (carried configuration inputs and original-measure review items, in precedence
    order). ``user_items`` are this page's saved review items in file order; items with a
    ``target`` are resolved here, the others identify which overrides a reviewer can edit.

    Returns ``overrides`` (corrected namespace), ``targets`` (one entry per user item, in
    the same order; None when unresolved) and ``conflicts``. A page without barline
    corrections passes its source-namespace overrides through unchanged.
    """
    source_boxes = {
        (box["system"], box["measure"]): box["bbox"] for box in measure_boxes(source_base)
    }
    corrected = measure_boxes(corrected_base, unit_sizes if structure_changed else None)
    conflicts: List[Dict[str, Any]] = []
    reported: set[str] = set()

    def report(kind, correction_type, item, location, anchor, candidates):
        conflict = {
            "page": page_index,
            "page_number": page_number,
            "kind": kind,
            "correction_type": correction_type,
            "item": deepcopy(item),
            "location": {"system": location[0], "measure": location[1]},
            "anchor_bbox": list(anchor) if anchor is not None else None,
            "candidates": candidates,
        }
        identity = json.dumps(
            [correction_type, item, conflict["location"]], sort_keys=True, default=str
        )
        if identity not in reported:
            reported.add(identity)
            conflicts.append(conflict)

    # Review items that address original measures, by the override key they produce.
    editable: Dict[Key, List[tuple[str, int]]] = {}
    for correction_type, field in ((MEASURE_TYPE, "interval"), (MMR_TYPE, "measure")):
        for index, item in enumerate(user_items.get(correction_type, [])):
            if is_anchored(item) or "system" not in item or field not in item:
                continue
            key = (int(item["system"]), int(item[field]))
            editable.setdefault(key, []).append((correction_type, index))

    mapped_legacy: List[tuple[Key, Key, Dict[str, Any]]] = []
    failed_items: set[tuple[str, int]] = set()
    legacy_targets: Dict[Key, Key] = {}
    for override in legacy_overrides:
        source_key = (int(override.get("system", -1)), int(override.get("measure", -1)))
        if not structure_changed:
            mapped_legacy.append((source_key, source_key, deepcopy(dict(override))))
            legacy_targets[source_key] = source_key
            continue
        anchor = source_boxes.get(source_key)
        key, reason, candidates = (None, "missing", [])
        if override.get("force_measure"):
            # An interval index cannot be carried across a barline change.
            reason = "force_measure"
        elif anchor is not None:
            key, reason, candidates = match_measure(anchor, corrected)
        if key is not None:
            item = deepcopy(dict(override))
            item["system"], item["measure"] = key
            mapped_legacy.append((source_key, key, item))
            legacy_targets[source_key] = key
            continue
        references = editable.get(source_key, [])
        if not references:
            report("carried", None, None, source_key, anchor, candidates)
        for correction_type, index in references:
            failed_items.add((correction_type, index))
            report(
                reason,
                correction_type,
                user_items[correction_type][index],
                source_key,
                anchor,
                candidates,
            )

    anchored: List[tuple[int, Key]] = []
    for index, item in enumerate(user_items.get(MMR_TYPE, [])):
        if not is_anchored(item):
            continue
        target = parse_target(item)
        key, reason, candidates = match_measure(target["bbox"], corrected)
        if key is None:
            failed_items.add((MMR_TYPE, index))
            report(
                reason,
                MMR_TYPE,
                item,
                (target["system"], target["measure"]),
                target["bbox"],
                candidates,
            )
            continue
        anchored.append((index, key))

    # Two review items for one measure need a decision. A review item replaces a carried
    # configuration override of the same measure, as it does without barline corrections.
    blocked: set[Key] = set()
    anchored_keys = {key for _, key in anchored}
    boxes_by_key = {(box["system"], box["measure"]): box["bbox"] for box in corrected}
    for key in sorted(anchored_keys):
        claimants = [(MMR_TYPE, index) for index, other in anchored if other == key]
        for source_key, mapped in legacy_targets.items():
            if mapped == key:
                claimants.extend(editable.get(source_key, []))
        if len(claimants) < 2:
            continue
        blocked.add(key)
        for correction_type, index in claimants:
            item = user_items[correction_type][index]
            failed_items.add((correction_type, index))
            location = (
                (item[TARGET_FIELD]["system"], item[TARGET_FIELD]["measure"])
                if is_anchored(item)
                else key
            )
            candidate = {"system": key[0], "measure": key[1], "bbox": boxes_by_key[key]}
            report("duplicate", correction_type, item, location, candidate["bbox"], [candidate])

    overrides = [
        item
        for _, key, item in mapped_legacy
        if key not in blocked and not (key in anchored_keys and not item.get("force_measure"))
    ]
    overrides.extend(
        _anchored_override(user_items[MMR_TYPE][index], page_index, key)
        for index, key in anchored
        if key not in blocked
    )

    anchored_by_index = dict(anchored)
    targets: Dict[str, List[Optional[Dict[str, int]]]] = {}
    for correction_type, field in ((MMR_TYPE, "measure"), (MEASURE_TYPE, "interval")):
        resolved = []
        for index, item in enumerate(user_items.get(correction_type, [])):
            key = None
            if (correction_type, index) not in failed_items:
                if is_anchored(item):
                    key = anchored_by_index.get(index) if correction_type == MMR_TYPE else None
                elif "system" in item and field in item:
                    source_key = (int(item["system"]), int(item[field]))
                    key = legacy_targets.get(source_key) if structure_changed else source_key
            resolved.append(None if key is None else {"system": key[0], "measure": key[1]})
        targets[correction_type] = resolved
    return {"overrides": overrides, "targets": targets, "conflicts": conflicts}


def map_movement_boundaries(
    boundaries: Sequence[Mapping[str, Any]],
    *,
    page_index: int,
    page_number: int,
    source_base: Mapping[str, Any],
    corrected_base: Mapping[str, Any],
    structure_changed: bool,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Translate source-namespace movement boundaries to corrected system indices.

    A barline correction can give an empty system its first measure, which moves the
    compact index of every following system.
    """
    if not structure_changed:
        return [deepcopy(dict(item)) for item in boundaries], []
    mapping = map_systems(source_base, corrected_base)
    mapped: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    for boundary in boundaries:
        system = int(boundary["system"])
        target = mapping.get(system)
        if target is None:
            conflicts.append(
                {
                    "page": page_index,
                    "page_number": page_number,
                    "kind": "movement_boundary",
                    "correction_type": MOVEMENT_TYPE,
                    "item": None,
                    "location": {"system": system, "measure": None},
                    "anchor_bbox": None,
                    "candidates": [],
                }
            )
            continue
        item = deepcopy(dict(boundary))
        item["system"] = target
        mapped.append(item)
    return mapped, conflicts
