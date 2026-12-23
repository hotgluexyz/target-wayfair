"""Tests for process-log bookmark id (SKU) and label on ProductsSink."""

import json
from unittest.mock import MagicMock

import pytest

from target_wayfair.export_errors import structured_export_error
from target_wayfair.sinks import ProductsSink
from target_wayfair.target import TargetWayfair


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


@pytest.fixture
def sink(tmp_path):
    """Build a Products sink with disposable config and no external API calls."""
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"client_id": "id", "client_secret": "secret", "supplier_id": "12"})
    )
    return ProductsSink(
        TargetWayfair(config=[str(config)]),
        "Products",
        {"type": "object", "properties": {"productId": {"type": "string"}}},
        ["productId"],
    )


@pytest.mark.parametrize("grouped", [False, True])
def test_image_validation_waits_and_fails_only_affected_sku(sink, monkeypatch, grouped):
    monkeypatch.setattr(sink, "find_catalog_item", lambda *_: None)
    monkeypatch.setattr(sink, "preprocess_record", lambda record, _: record)
    sleep = MagicMock()
    monkeypatch.setattr("target_wayfair.client.time.sleep", sleep)
    pending = {
        "supplierPartNumber": "A",
        "validationStatus": "DISPATCHED",
        "submissionStatus": "VALIDATING",
    }
    valid = {
        "supplierPartNumber": "B",
        "validationStatus": "VALIDATED",
        "submissionStatus": "COMPLETED",
        "validationFlaws": [{"attributeId": "core::productName", "flawType": "WARNING"}],
    }
    failed = {
        "supplierPartNumber": "A",
        "validationStatus": "VALIDATED" if grouped else "FAILED",
        "submissionStatus": "COMPLETED" if grouped else "VALIDATION_FAILED",
        "validationFlaws": [
            {
                "attributeId": "media::imageValue",
                "flawType": "WARNING" if grouped else "ERROR",
                "flaw": "Unable to download",
            }
        ],
    }
    polls = iter([pending, failed])

    def graphql(query, variables=None):
        if "submitV2" in query:
            return {"data": {"productAddition": {"submitV2": {"productAdditionRequestId": "job"}}}}
        rows = [next(polls), valid] if grouped else [next(polls)]
        return {"data": {"productAddition": {"submissionsV2": {"productAdditionStatus": rows}}}}

    monkeypatch.setattr(sink, "_graphql", graphql)
    for sku in ["A", "B"] if grouped else ["A"]:
        attributes = [{"attributeId": "media::imageValue", "value": "https://example.com/a.png"}]
        if grouped:
            attributes.extend(
                [
                    {
                        "attributeId": "variantGrouping::variantType",
                        "value": "Primary Variant" if sku == "A" else "Non-Primary Variant",
                    },
                    {"attributeId": "variantGrouping::groupReferenceId", "value": "group"},
                ]
            )
        for attr in attributes:
            attr.update(parentRank=1, rank=1)
        sink.process_record({"productId": sku, "classId": "12", "attributes": attributes}, {})
    sink.clean_up()
    sleep.assert_called_once()
    summary = sink.latest_state["summary"]["Products"]
    assert (summary["fail"], summary["success"]) == (1, int(grouped))
    bookmark = next(row for row in sink.latest_state["bookmarks"]["Products"] if row["id"] == "A")
    assert "media::imageValue" in bookmark["error"]
    assert "Unable to download" in bookmark["error"]


@pytest.mark.parametrize("failure", ["media", "name", "missing_request_id"])
def test_update_failure_logs_confirmed_changes(sink, monkeypatch, caplog, failure):
    """Log confirmations while keeping the failed bookmark in the standard format."""
    caplog.set_level("INFO", logger="singer")

    def graphql(query, variables):
        """Return a catalog match and the responses for this failure case."""
        if "supplierCatalogItems" in query:
            assert variables["part"] == "supplier-part"
            return {
                "data": {
                    "supplierCatalogItems": {
                        "catalogItems": [
                            {
                                "supplierPartNumber": "supplier-part",
                                "class": {"classId": "54"},
                                "marketContext": {
                                    "locale": "en-US",
                                    "country": "US",
                                    "brand": "WF",
                                },
                                "attributes": [],
                                "salesChannels": [],
                            }
                        ]
                    }
                }
            }
        if "mutation" in query:
            payload = variables["input"]
            assert payload["validateOnly"] is False
            [item] = payload["catalogItemsToUpdate"]
            assert item["supplierPartNumber"] == "supplier-part"
            if failure == "missing_request_id":
                assert "updateMarketSpecificCatalogItems" in query
                return {"data": {"updateCatalogEntitiesMutations": None}}
            if "updateMarketSpecificCatalogItems" in query:
                assert item == {"supplierPartNumber": "supplier-part", "itemName": "Oak Chair"}
                operation, request = "updateMarketSpecificCatalogItems", "name-request"
            else:
                assert item["mediaUrl"] == "https://example.test/chair.jpg"
                operation, request = "updateCatalogItemsMedia", "media-request"
            return {"data": {"updateCatalogEntitiesMutations": {operation: {"requestId": request}}}}
        assert failure != "missing_request_id", "Cannot poll without a request ID"
        if variables["input"]["requestId"] == "name-request":
            status = {
                "status": "COMPLETED",
                "validationOnly": False,
                "problems": [],
                "successfulUpdates": [{"catalogEntityProperty": "ITEM_NAME"}],
            }
            if failure == "name":
                status = {
                    "status": "BLOCKED",
                    "validationOnly": True,
                    "successfulUpdates": [{"catalogEntityProperty": "ITEM_TAXONOMY_ATTRIBUTES"}],
                    "problems": [
                        {
                            "code": "4101",
                            "detail": "Name too long",
                            "catalogEntityProperty": "ITEM_NAME",
                        }
                    ],
                }
        else:
            assert failure == "media"
            status = {
                "status": "BLOCKED",
                "validationOnly": False,
                "problems": [
                    {
                        "code": "INVALID_IMAGE",
                        "detail": "Image could not be downloaded",
                        "catalogEntityProperty": "ITEM_MEDIA",
                    }
                ],
                "successfulUpdates": [],
            }
        return {"data": {"statusOfUpdateRequest": status}}

    monkeypatch.setattr(sink, "_graphql", graphql)
    sink.process_record(
        {
            "productId": "singer-id",
            "attributes": [
                {"attributeId": "core::supplierPartNumber", "value": "supplier-part"},
                {"attributeId": "core::productName", "value": "Oak Chair"},
                {"attributeId": "media::imageValue", "value": "https://example.test/chair.jpg"},
            ],
        },
        {},
    )
    [bookmark] = sink.latest_state["bookmarks"]["Products"]
    assert bookmark["id"] == "singer-id"
    assert bookmark["success"] is False
    assert "wayfair_update" not in bookmark
    if failure == "media":
        assert "applied ['ITEM_NAME']" in caplog.text
        assert "media::imageValue" in bookmark["error"] and "INVALID_IMAGE" in bookmark["error"]
    elif failure == "name":
        assert "validated ['ITEM_TAXONOMY_ATTRIBUTES']" in caplog.text
        assert "core::productName" in bookmark["error"] and "4101" in bookmark["error"]
    else:
        assert "returned no request ID for supplier-part" in bookmark["error"]
    assert sink.latest_state["summary"]["Products"]["fail"] == 1


@pytest.mark.parametrize("second_new_variant", [True, False])
def test_catalog_update_and_variant_additions(sink, monkeypatch, second_new_variant):
    """Existing members update without counting toward the minimum for additions."""

    def record(sku, name, variant_type):
        """Build a record in the same contiguous variant group."""
        return {
            "productId": sku,
            "attributes": [
                {"attributeId": "core::productName", "value": name},
                {"attributeId": "variantGrouping::variantType", "value": variant_type},
                {"attributeId": "variantGrouping::groupReferenceId", "value": "group"},
            ],
        }

    oak = record("existing", "Oak", "Non-Primary Variant")
    monkeypatch.setattr(sink, "processed_hashes", [sink.build_record_hash(oak)])
    monkeypatch.setattr(
        sink, "find_catalog_item", lambda sku, _: {"attributes": []} if sku == "existing" else None
    )
    monkeypatch.setattr(sink, "preprocess_record", lambda record, _: record)
    writes = []

    def update(operation, input_type, payload, expected):
        """Capture item names in submission order."""
        writes.append(payload["catalogItemsToUpdate"][0]["itemName"])
        return "applied"

    def submit(records):
        """Capture the part numbers sent together in a single create request."""
        ids = [record["productId"] for record in records]
        writes.append(ids)
        return "create", [
            {"supplierPartNumber": sku, "validationStatus": "VALIDATED"} for sku in ids
        ]

    monkeypatch.setattr(sink, "update_catalog_item", update)
    monkeypatch.setattr(sink, "submit_records", submit)
    for product in [
        record("new-primary", "A", "Primary Variant"),
        oak,
        record("existing", "Walnut", "Non-Primary Variant"),
        oak,
    ]:
        sink.process_record(product, {})
    if second_new_variant:
        sink.process_record(record("new-secondary", "C", "Non-Primary Variant"), {})
    sink.clean_up()
    summary = sink.latest_state["summary"]["Products"]
    assert summary["updated"] == 3
    assert summary["existing"] == 0
    if second_new_variant:
        assert writes == ["Oak", "Walnut", "Oak", ["new-primary", "new-secondary"]]
        assert (summary["success"], summary["fail"]) == (2, 0)
    else:
        assert writes == ["Oak", "Walnut", "Oak"]
        assert (summary["success"], summary["fail"]) == (0, 1)
        bookmark = next(
            row for row in sink.latest_state["bookmarks"]["Products"] if row["id"] == "new-primary"
        )
        assert "at least 2 new variant SKUs" in bookmark["error"]


def test_partial_market_matches_birch_lane_channel(sink, monkeypatch):
    """A partial input selects the channel with the documented brand abbreviation."""
    channel = {"marketContext": {"locale": "en-US", "country": "US", "brand": "BL"}}

    def graphql(query, variables):
        """Return a primary Wayfair market and the requested Birch Lane channel."""
        assert variables["market"] == {
            "locale": "en-US",
            "country": "UNITED_STATES",
            "brand": "BIRCHLANE",
        }
        return {
            "data": {
                "supplierCatalogItems": {
                    "catalogItems": [
                        {
                            "supplierPartNumber": "part",
                            "marketContext": {"locale": "en-US", "country": "US", "brand": "WF"},
                            "salesChannels": [channel],
                        }
                    ]
                }
            }
        }

    monkeypatch.setattr(sink, "_graphql", graphql)
    market = sink.resolve_market_context({"marketContext": {"brand": "BIRCHLANE"}})
    assert sink.find_catalog_item("part", market) == channel


@pytest.mark.parametrize(
    ("attributes", "message"),
    [
        ([None], "attributes must be objects"),
        ([{"attributeId": "height", "value": "10"}], "catalog item part has no class ID"),
    ],
)
def test_invalid_update_inputs_fail_before_mutating(sink, monkeypatch, attributes, message):
    """Report the bad input or missing catalog data in the product bookmark."""
    graphql = MagicMock(
        return_value={
            "data": {
                "supplierCatalogItems": {
                    "catalogItems": [
                        {
                            "supplierPartNumber": "part",
                            "marketContext": {"locale": "en-US", "country": "US", "brand": "WF"},
                            "salesChannels": [],
                            "class": None,
                            "attributes": [
                                {
                                    "attribute": {"attributeId": "height"},
                                    "chosenAttributeValues": [],
                                    "permission": {"canEdit": {"isAllowed": True}},
                                }
                            ],
                        }
                    ]
                }
            }
        }
    )
    monkeypatch.setattr(sink, "_graphql", graphql)
    sink.process_record({"productId": "part", "attributes": attributes}, {})

    [bookmark] = sink.latest_state["bookmarks"]["Products"]
    assert bookmark["success"] is False
    assert message in bookmark["error"]
    assert ["supplierCatalogItems" in call.args[0] for call in graphql.call_args_list] == (
        [] if attributes == [None] else [True]
    )


@pytest.mark.parametrize("value", ["NaN", "inf", "-Infinity", "1e9999"])
def test_non_finite_decimal_fails_taxonomy_validation(sink, value):
    """Decimal taxonomy fields reject parseable but non-finite values."""
    spec = {"valueFormat": {"datatype": "DECIMAL"}}
    assert "not a finite decimal" in sink.describe_attribute_value_issue("13779", value, spec)
