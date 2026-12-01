"""Tests for process-log bookmark id (SKU) and label on ProductsSink."""

from unittest.mock import MagicMock

from target_wayfair.export_errors import structured_export_error
from target_wayfair.sinks import ProductsSink


def test_bookmark_label_includes_nonempty_label():
    assert ProductsSink._bookmark_label({"label": "Sample Bed"}) == {
        "label": "Sample Bed"
    }


def test_bookmark_label_omits_missing_or_empty():
    assert ProductsSink._bookmark_label({}) == {}
    assert ProductsSink._bookmark_label({"label": ""}) == {}
    assert ProductsSink._bookmark_label({"label": None}) == {}


def test_product_error_state_sets_sku_id_and_label():
    sink = ProductsSink.__new__(ProductsSink)
    sink._build_record_error_state = MagicMock(
        side_effect=lambda error, **kwargs: {
            "success": False,
            "error": str(error),
            **(kwargs.get("identifiers") or {}),
        }
    )

    record = {
        "productId": "CB-1001",
        "label": "Canvas Bag",
        "classId": "12",
        "attributes": [],
    }
    error = structured_export_error(
        {"core::color": ["value 'Teal' is not an allowed value"]}
    )
    state = ProductsSink._product_error_state(
        sink,
        error,
        record=record,
        external_id="6b086464ee238d287b13ebe7",
    )

    assert state["id"] == "CB-1001"
    assert state["label"] == "Canvas Bag"
    assert state["success"] is False
    sink._build_record_error_state.assert_called_once()
    call_kwargs = sink._build_record_error_state.call_args.kwargs
    assert call_kwargs["identifiers"] == {"id": "CB-1001"}
    assert call_kwargs["external_id"] == "6b086464ee238d287b13ebe7"


def test_product_error_state_omits_id_when_product_id_missing():
    sink = ProductsSink.__new__(ProductsSink)
    sink._build_record_error_state = MagicMock(
        side_effect=lambda error, **kwargs: {
            "success": False,
            "error": str(error),
            **(kwargs.get("identifiers") or {}),
        }
    )

    state = ProductsSink._product_error_state(
        sink,
        Exception("missing required fields"),
        record={"label": "No SKU"},
    )

    assert "id" not in state
    assert state["label"] == "No SKU"
    call_kwargs = sink._build_record_error_state.call_args.kwargs
    assert call_kwargs["identifiers"] == {}
