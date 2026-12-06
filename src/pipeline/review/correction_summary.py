"""Pure classification summary for saved manual barline and MMR corrections.

Note: The returned counts describe correction workload on the given input
only and are not an accuracy estimate.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from src.pipeline.steps.manual_corrections import normalise_measure_overrides

_BARLINE_OPS = frozenset({"add_barline", "remove_barline"})
_MMR_OPS = frozenset({"set_measure_span", "suppress"})

_Number = Union[int, float]
_BBox = Tuple[_Number, _Number, _Number, _Number]
_BarlineKey = Tuple[str, int, _BBox]
_MeasureKey = Tuple[int, int, int]


def _require_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    return value


def _validate_bbox(bbox: Any, context: str) -> _BBox:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError(f"{context} requires a 4-value bbox")
    coords: List[_Number] = []
    for coord in bbox:
        if isinstance(coord, bool) or not isinstance(coord, (int, float)):
            raise ValueError(f"{context} bbox coordinates must be numbers")
        if isinstance(coord, float) and not math.isfinite(coord):
            raise ValueError(f"{context} bbox coordinates must be finite")
        coords.append(coord)
    return (coords[0], coords[1], coords[2], coords[3])


def _extract_items(payload: Optional[Dict[str, Any]], label: str) -> List[Dict[str, Any]]:
    if payload is None:
        return []
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a dict or None")
    if "items" not in payload:
        return []
    items = payload["items"]
    if not isinstance(items, list):
        raise ValueError(f"{label}['items'] must be a list")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{label} items must be dicts")
    return items


def _summarize_barlines(barline_payload: Optional[Dict[str, Any]]) -> Dict[str, int]:
    counts = {
        "records": 0,
        "duplicates": 0,
        "missed": 0,
        "false_positive": 0,
    }
    seen: Set[_BarlineKey] = set()
    for item in _extract_items(barline_payload, "barline_payload"):
        op = item.get("op")
        if not isinstance(op, str) or not op:
            raise ValueError("barline correction item requires a string 'op'")
        if op not in _BARLINE_OPS:
            continue

        if "page" not in item:
            raise ValueError("barline correction item requires 'page'")
        page = _require_int(item["page"], "page")
        bbox = _validate_bbox(item.get("bbox"), "barline correction item")

        counts["records"] += 1
        key: _BarlineKey = (op, page, bbox)
        if key in seen:
            counts["duplicates"] += 1
            continue
        seen.add(key)

        if op == "add_barline":
            counts["missed"] += 1
        else:
            counts["false_positive"] += 1

    return counts


def _extract_auto_skips(auto_mmr_payload: Optional[Dict[str, Any]]) -> Dict[_MeasureKey, int]:
    if auto_mmr_payload is not None and not isinstance(auto_mmr_payload, dict):
        raise ValueError("auto_mmr_payload must be a dict or None")
    overrides = normalise_measure_overrides(auto_mmr_payload)
    auto_skips: Dict[_MeasureKey, int] = {}
    for override in overrides:
        page = override.get("page")
        system = override.get("system")
        measure = override.get("measure")
        if (
            isinstance(page, bool)
            or not isinstance(page, int)
            or isinstance(system, bool)
            or not isinstance(system, int)
            or isinstance(measure, bool)
            or not isinstance(measure, int)
        ):
            continue
        key: _MeasureKey = (page, system, measure)
        if "skip" not in override:
            continue
        skip = override["skip"]
        if skip is None or isinstance(skip, bool) or not isinstance(skip, int) or skip <= 0:
            auto_skips.pop(key, None)
        else:
            auto_skips[key] = skip
    return auto_skips


def _summarize_mmr(
    mmr_payload: Optional[Dict[str, Any]],
    auto_mmr_payload: Optional[Dict[str, Any]],
) -> Dict[str, int]:
    counts = {
        "records": 0,
        "superseded": 0,
        "missed": 0,
        "false_positive": 0,
        "length_changed": 0,
        "unchanged": 0,
        "no_effect": 0,
        "anchored_unclassified": 0,
    }
    auto_skips = _extract_auto_skips(auto_mmr_payload)
    latest_by_key: Dict[_MeasureKey, Tuple[str, Optional[int]]] = {}

    for item in _extract_items(mmr_payload, "mmr_payload"):
        op = item.get("op")
        if not isinstance(op, str) or not op:
            raise ValueError("MMR correction item requires a string 'op'")
        if op not in _MMR_OPS:
            continue

        if "page" not in item:
            raise ValueError("MMR correction item requires 'page'")
        page = _require_int(item["page"], "page")

        measure_span: Optional[int] = None
        if op == "set_measure_span":
            if "measure_span" not in item:
                raise ValueError("set_measure_span item requires 'measure_span'")
            measure_span = _require_int(item["measure_span"], "measure_span")
            if measure_span < 1:
                raise ValueError("MMR measure_span manual corrections must be >= 1")

        if "target" in item:
            target = item["target"]
            if not isinstance(target, dict) or not target:
                raise ValueError("anchored MMR correction item requires a non-empty dict 'target'")
            if "bbox" in target:
                _validate_bbox(target["bbox"], "anchored MMR correction item target")
            counts["records"] += 1
            counts["anchored_unclassified"] += 1
            continue

        if "system" not in item or "measure" not in item:
            raise ValueError("MMR correction item requires 'system' and 'measure' or 'target'")
        system = _require_int(item["system"], "system")
        measure = _require_int(item["measure"], "measure")

        counts["records"] += 1
        key: _MeasureKey = (page, system, measure)
        if key in latest_by_key:
            counts["superseded"] += 1
        latest_by_key[key] = (op, measure_span)

    for key, (op, measure_span) in latest_by_key.items():
        auto_skip = auto_skips.get(key)
        # measure_span=1 is skip=0 (no multi-measure rest), the same as a suppress.
        if op == "set_measure_span" and measure_span is not None and measure_span > 1:
            if auto_skip is None:
                counts["missed"] += 1
            elif measure_span - 1 == auto_skip:
                counts["unchanged"] += 1
            else:
                counts["length_changed"] += 1
        else:
            if auto_skip is not None:
                counts["false_positive"] += 1
            else:
                counts["no_effect"] += 1

    return counts


def summarize_corrections(
    barline_payload: Optional[Dict[str, Any]] = None,
    mmr_payload: Optional[Dict[str, Any]] = None,
    auto_mmr_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, int]]:
    """Classify saved manual barline and MMR corrections against automatic overrides."""
    return {
        "barlines": _summarize_barlines(barline_payload),
        "mmr": _summarize_mmr(mmr_payload, auto_mmr_payload),
    }
