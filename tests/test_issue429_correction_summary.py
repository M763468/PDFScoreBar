import copy
import json

import pytest

from src.pipeline.review.correction_summary import summarize_corrections


def test_none_and_empty_payloads_return_zero_counts_json_serializable():
    result = summarize_corrections(None, None, None)
    assert result == {
        "barlines": {
            "records": 0,
            "duplicates": 0,
            "missed": 0,
            "false_positive": 0,
        },
        "mmr": {
            "records": 0,
            "superseded": 0,
            "missed": 0,
            "false_positive": 0,
            "length_changed": 0,
            "unchanged": 0,
            "no_effect": 0,
            "anchored_unclassified": 0,
        },
    }
    assert json.loads(json.dumps(result)) == result

    empty_result = summarize_corrections({"items": []}, {"items": []}, {"measure_overrides": []})
    assert empty_result == result


def test_barline_classification_and_duplicates():
    barline_payload = {
        "schema_version": 1,
        "items": [
            {"op": "add_barline", "page": 1, "bbox": [10, 20, 12, 80]},
            {"op": "add_barline", "page": 1, "bbox": [10, 20, 12, 80]},
            {"op": "add_barline", "page": 1, "bbox": [10.0, 20.0, 12.0, 80.0]},
            {"op": "remove_barline", "page": 1, "bbox": [10, 20, 12, 80]},
            {"op": "remove_barline", "page": 2, "bbox": [10, 20, 12, 80]},
            {"op": "remove_barline", "page": 2, "bbox": [10, 20, 12, 80]},
            {"op": "add_barline", "page": 2, "bbox": [30, 20, 32, 80]},
        ],
    }

    result = summarize_corrections(barline_payload, None, None)
    assert result["barlines"] == {
        "records": 7,
        "duplicates": 3,
        "missed": 2,
        "false_positive": 2,
    }


def test_mmr_classification_every_category_and_superseded():
    mmr_payload = {
        "schema_version": 1,
        "items": [
            # (1, 1, 1): missed (no auto skip)
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 1, "measure_span": 4},
            # (1, 1, 2): auto skip=0 counts as no skip -> missed
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 2, "measure_span": 2},
            # (1, 1, 3): superseded twice, last wins -> unchanged (auto skip=3, span=4 => 4-1==3)
            {"op": "suppress", "page": 1, "system": 1, "measure": 3},
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 3, "measure_span": 5},
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 3, "measure_span": 4},
            # (1, 1, 4): auto skip=2, span=5 => length_changed
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 4, "measure_span": 5},
            # (1, 2, 1): superseded once, last is suppress with auto skip=4 => false_positive
            {"op": "set_measure_span", "page": 1, "system": 2, "measure": 1, "measure_span": 4},
            {"op": "suppress", "page": 1, "system": 2, "measure": 1},
            # (1, 2, 2): suppress with no auto skip => no_effect
            {"op": "suppress", "page": 1, "system": 2, "measure": 2},
            # (1, 2, 3): suppress where auto has skip=None => no_effect
            {"op": "suppress", "page": 1, "system": 2, "measure": 3},
            # (1, 2, 4): set_measure_span where auto has set_number only (no skip) => missed
            {"op": "set_measure_span", "page": 1, "system": 2, "measure": 4, "measure_span": 3},
        ],
    }
    auto_mmr_payload = {
        "measure_overrides": [
            {"page": 1, "system": 1, "measure": 2, "skip": 0},
            {"page": 1, "system": 1, "measure": 3, "skip": 3},
            {"page": 1, "system": 1, "measure": 4, "skip": 2},
            {"page": 1, "system": 2, "measure": 1, "skip": 4},
            {"page": 1, "system": 2, "measure": 3, "skip": None},
            {"page": 1, "system": 2, "measure": 4, "set_number": 12},
        ]
    }

    result = summarize_corrections(None, mmr_payload, auto_mmr_payload)
    assert result["mmr"] == {
        "records": 11,
        "superseded": 3,
        "missed": 3,
        "false_positive": 1,
        "length_changed": 1,
        "unchanged": 1,
        "no_effect": 2,
        "anchored_unclassified": 0,
    }


def test_mmr_legacy_overrides_shape_and_anchored_items():
    mmr_payload = {
        "items": [
            {
                "op": "set_measure_span",
                "page": 1,
                "measure_span": 6,
                "target": {"bbox": [100, 200, 180, 240]},
            },
            {
                "op": "suppress",
                "page": 2,
                "target": {"bbox": [50, 100, 90, 140]},
            },
            {"op": "suppress", "page": 1, "system": 1, "measure": 1},
        ]
    }
    auto_mmr_payload = {
        "overrides": [
            {"page": 1, "system": 1, "measure": 1, "skip": 2},
        ]
    }

    result = summarize_corrections(None, mmr_payload, auto_mmr_payload)
    assert result["mmr"] == {
        "records": 3,
        "superseded": 0,
        "missed": 0,
        "false_positive": 1,
        "length_changed": 0,
        "unchanged": 0,
        "no_effect": 0,
        "anchored_unclassified": 2,
    }


def test_other_ops_are_ignored_and_not_counted_in_records():
    barline_payload = {
        "items": [
            {"op": "noop_barline", "page": 1},
            {"op": "add_barline", "page": 1, "bbox": [1, 2, 3, 4]},
        ]
    }
    mmr_payload = {
        "items": [
            {"op": "set_number", "page": 1, "system": 1, "measure": 1, "set_number": 5},
            {"op": "suppress", "page": 1, "system": 1, "measure": 2},
        ]
    }

    result = summarize_corrections(barline_payload, mmr_payload, None)
    assert result["barlines"] == {
        "records": 1,
        "duplicates": 0,
        "missed": 1,
        "false_positive": 0,
    }
    assert result["mmr"] == {
        "records": 1,
        "superseded": 0,
        "missed": 0,
        "false_positive": 0,
        "length_changed": 0,
        "unchanged": 0,
        "no_effect": 1,
        "anchored_unclassified": 0,
    }


@pytest.mark.parametrize(
    ("barline_payload", "mmr_payload", "auto_mmr_payload"),
    [
        (["not-a-dict"], None, None),
        (None, ["not-a-dict"], None),
        (None, None, ["not-a-dict"]),
        ({"items": "not-a-list"}, None, None),
        ({"items": ["not-a-dict"]}, None, None),
        ({"items": [{"page": 1, "bbox": [0, 1, 2, 3]}]}, None, None),
        ({"items": [{"op": 123, "page": 1, "bbox": [0, 1, 2, 3]}]}, None, None),
        ({"items": [{"op": "add_barline", "bbox": [0, 1, 2, 3]}]}, None, None),
        ({"items": [{"op": "add_barline", "page": True, "bbox": [0, 1, 2, 3]}]}, None, None),
        ({"items": [{"op": "add_barline", "page": "1", "bbox": [0, 1, 2, 3]}]}, None, None),
        ({"items": [{"op": "add_barline", "page": 1, "bbox": [0, 1, 2]}]}, None, None),
        ({"items": [{"op": "add_barline", "page": 1, "bbox": [0, 1, 2, "3"]}]}, None, None),
        ({"items": [{"op": "remove_barline", "page": 1, "bbox": [0, 1, 2, False]}]}, None, None),
        (
            {"items": [{"op": "remove_barline", "page": 1, "bbox": [0, 1, 2, float("nan")]}]},
            None,
            None,
        ),
        (None, {"items": "not-a-list"}, None),
        (None, {"items": ["not-a-dict"]}, None),
        (None, {"items": [{"page": 1, "system": 1, "measure": 1}]}, None),
        (None, {"items": [{"op": "suppress", "system": 1, "measure": 1}]}, None),
        (None, {"items": [{"op": "suppress", "page": 1.5, "system": 1, "measure": 1}]}, None),
        (None, {"items": [{"op": "suppress", "page": 1, "system": 1}]}, None),
        (None, {"items": [{"op": "suppress", "page": 1, "system": True, "measure": 1}]}, None),
        (None, {"items": [{"op": "set_measure_span", "page": 1, "system": 1, "measure": 1}]}, None),
        (
            None,
            {
                "items": [
                    {
                        "op": "set_measure_span",
                        "page": 1,
                        "system": 1,
                        "measure": 1,
                        "measure_span": 0,
                    }
                ]
            },
            None,
        ),
        (
            None,
            {
                "items": [
                    {
                        "op": "set_measure_span",
                        "page": 1,
                        "system": 1,
                        "measure": 1,
                        "measure_span": True,
                    }
                ]
            },
            None,
        ),
        (None, {"items": [{"op": "suppress", "page": 1, "target": {}}]}, None),
        (None, {"items": [{"op": "suppress", "page": 1, "target": "bad"}]}, None),
        (None, {"items": [{"op": "suppress", "page": 1, "target": {"bbox": [1, 2, 3]}}]}, None),
    ],
)
def test_invalid_inputs_raise_value_error(barline_payload, mmr_payload, auto_mmr_payload):
    with pytest.raises(ValueError):
        summarize_corrections(barline_payload, mmr_payload, auto_mmr_payload)


def test_inputs_are_not_mutated():
    barline_payload = {
        "items": [
            {"op": "add_barline", "page": 1, "bbox": [10, 20, 30, 40]},
            {"op": "other_op", "page": 1},
        ]
    }
    mmr_payload = {
        "items": [
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 1, "measure_span": 3},
            {"op": "suppress", "page": 1, "target": {"bbox": [5, 6, 7, 8]}},
        ]
    }
    auto_mmr_payload = {
        "measure_overrides": [
            {"page": 1, "system": 1, "measure": 1, "skip": 2},
        ]
    }

    barline_before = copy.deepcopy(barline_payload)
    mmr_before = copy.deepcopy(mmr_payload)
    auto_before = copy.deepcopy(auto_mmr_payload)

    summarize_corrections(barline_payload, mmr_payload, auto_mmr_payload)

    assert barline_payload == barline_before
    assert mmr_payload == mmr_before
    assert auto_mmr_payload == auto_before


def test_measure_span_one_is_no_mmr_like_suppress():
    mmr_payload = {
        "items": [
            # (1, 1, 1): span 1 with no auto MMR -> no_effect (an ordinary measure is not a missed detection)
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 1, "measure_span": 1},
            # (1, 1, 2): span 1 where auto has skip=3 -> false_positive (the MMR was removed)
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 2, "measure_span": 1},
            # (1, 1, 3): span 1 where auto skip is 0 -> no_effect
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 3, "measure_span": 1},
            # (1, 1, 4): span 2 stays a real MMR correction -> missed
            {"op": "set_measure_span", "page": 1, "system": 1, "measure": 4, "measure_span": 2},
        ]
    }
    auto_mmr_payload = {
        "measure_overrides": [
            {"page": 1, "system": 1, "measure": 2, "skip": 3},
            {"page": 1, "system": 1, "measure": 3, "skip": 0},
        ]
    }
    assert summarize_corrections(None, mmr_payload, auto_mmr_payload)["mmr"] == {
        "records": 4,
        "superseded": 0,
        "missed": 1,
        "false_positive": 1,
        "length_changed": 0,
        "unchanged": 0,
        "no_effect": 2,
        "anchored_unclassified": 0,
    }
