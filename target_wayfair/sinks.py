from urllib.parse import urlsplit

import singer
from hotglue_singer_sdk.exceptions import FatalAPIError

from target_wayfair.client import WayfairSink
from target_wayfair.export_errors import general_export_error, structured_export_error
from target_wayfair.submission_batch import (
    attribute_errors_from_status_row,
    index_submission_rows_by_supplier_part,
    parse_variant_group_ref,
)

LOGGER = singer.get_logger()


class ProductsSink(WayfairSink):
    """Sink for the 'Products' stream.

    Standalone records are one ``productAddition.submitV2`` each. Primary /
    Non-Primary variant SKUs that share a ``groupReferenceId`` are buffered and
    submitted in a single ``submitV2``. The stream must list each variant group
    contiguously.

    Expected record shape::

        {
            "productId": "<your internal SKU / reference>",
            "label": "<optional Plytix product label for process logs>",
            "classId": "<Wayfair taxonomyCategoryId, e.g. '12' for Beds>",
            "attributes": [
                {
                    "attributeId": "core::supplierPartNumber",
                    "value": "YOUR-SKU-001",
                    "parentRank": 1,
                    "rank": 1,
                },
                {
                    "attributeId": "core::productName",
                    "value": "My Bed",
                    "parentRank": 1,
                    "rank": 1,
                },
                {
                    "attributeId": "variantGrouping::variantType",
                    "value": "Primary Variant",
                    "parentRank": 1,
                    "rank": 1,
                },
                {
                    "attributeId": "variantGrouping::groupReferenceId",
                    "value": "GRP-001",
                    "parentRank": 1,
                    "rank": 1,
                },
            ],
            "marketContext": {
                "locale": "en-US",
                "country": "UNITED_STATES",
                "brand": "WAYFAIR",
            },
        }
    """

    name = "Products"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Custom: defer Primary / Non-Primary rows until the variant group is flushed.
        self._variant_batch: list[dict] = []
        self._variant_group_key: str | None = None

    def preprocess_record(self, record: dict, context: dict) -> dict:
        """Validate required fields and drop attributes Wayfair does not support."""
        missing = [f for f in ("productId", "classId", "attributes") if not record.get(f)]
        if missing:
            raise general_export_error(
                f"Wayfair Products record is missing required fields: {', '.join(missing)}"
            )

        attributes = record["attributes"]
        if not isinstance(attributes, list):
            raise general_export_error(
                "Wayfair Products record 'attributes' must be a list"
            )

        supported = self.get_supported_attributes(
            record["classId"], self.resolve_market_context(record)
        )
        attributes = self.ensure_class_name_attribute(
            attributes, record["classId"], supported
        )
        kept = []
        dropped = []
        for attr in attributes:
            attr_id = attr.get("attributeId")
            if attr_id is not None and str(attr_id) in supported:
                kept.append(attr)
            else:
                dropped.append(attr_id)

        if dropped:
            LOGGER.info(
                "Dropped %d unsupported attribute(s) for product %s classId %s: %s",
                len(dropped),
                record.get("productId"),
                record.get("classId"),
                dropped,
            )

        if not kept:
            raise general_export_error(
                f"Wayfair Products record for {record.get('productId')} has no "
                f"attributes supported by classId {record.get('classId')}"
            )

        record["attributes"] = kept
        for i, attr in enumerate(record["attributes"]):
            for field in ("attributeId", "value", "parentRank", "rank"):
                if attr.get(field) is None:
                    raise general_export_error(
                        f"attributes[{i}] is missing required field '{field}'"
                    )

        attribute_errors: dict[str, list[str]] = {}
        for attr in record["attributes"]:
            spec = supported[str(attr["attributeId"])]
            attr["value"] = self.normalize_attribute_value(attr["value"], spec)
            issue = self.describe_attribute_value_issue(
                attr["attributeId"], attr.get("value"), spec
            )
            if issue:
                attribute_errors.setdefault(str(attr["attributeId"]), []).append(issue)

        if attribute_errors:
            raise structured_export_error(attribute_errors)

        return record

    def process_record(self, record: dict, context: dict) -> None:
        """Update catalog matches individually and buffer only new variant SKUs."""
        if not self.latest_state:
            self.init_state()

        snapshot_field_values = context.pop(self.TARGET_STATE_FIELD_VALUES_CONTEXT_KEY, None)
        if snapshot_field_values is None and self._target_state_fields:
            snapshot_field_values = self.capture_target_state_field_values(record)
        external_id = None
        external_id_key = self._target.EXTERNAL_ID_KEY

        try:
            if self.name not in self.allows_externalid and (
                record.get(external_id_key) or record.get(external_id_key.lower())
            ):
                external_id = record.pop(external_id_key, None) or record.pop(
                    external_id_key.lower(), None
                )

            if not record.get("productId") or not isinstance(record.get("attributes"), list):
                raise general_export_error(
                    "Wayfair Products requires a productId and an attributes list"
                )
            if any(not isinstance(attribute, dict) for attribute in record["attributes"]):
                raise general_export_error("Wayfair Products attributes must be objects")
            catalog_item = self.find_catalog_item(
                self.resolve_submission_product_id(record), self.resolve_market_context(record)
            )
            if catalog_item is None:
                record = self.preprocess_record(record, context)

            if record and external_id:
                record[self._target.EXTERNAL_ID_KEY] = external_id
        except Exception as e:
            self.logger.exception(f"Preprocess record error {str(e)}")
            self.update_state(
                self._product_error_state(
                    e,
                    record=record,
                    external_id=external_id,
                ),
                record=record,
            )
            return

        record_hash = self.build_record_hash(record)

        if catalog_item is None and record_hash in self.processed_hashes:
            self.logger.info(f"Record of type {self.name} already exists with hash: {record_hash}")
            return

        existing_state = self.get_existing_state(record_hash) if catalog_item is None else None

        if self.name in self.allows_externalid:
            external_id = record.get(external_id_key) or record.get(external_id_key.lower())
        else:
            external_id = record.pop(external_id_key, None) or record.pop(
                external_id_key.lower(), None
            )

        if existing_state:
            return self.update_state(
                existing_state,
                is_duplicate=True,
                record=record,
            )
        # Keep new variants together even when an existing member updates between them.
        grouping = parse_variant_group_ref(record)
        if self._variant_group_key and (
            grouping is None or self._variant_group_key != grouping.group_reference_id
        ):
            self._flush_variant_batch()
        if grouping and catalog_item is None:
            self._variant_group_key = grouping.group_reference_id
            self._variant_batch.append(
                {
                    "record": record,
                    "record_hash": record_hash,
                    "external_id": external_id,
                    "snapshot_field_values": snapshot_field_values,
                }
            )
            LOGGER.info(
                "Buffered variant SKU %s in group %s (%d in batch)",
                record.get("productId"),
                grouping.group_reference_id,
                len(self._variant_batch),
            )
            return

        self._submit_single_record(
            record,
            record_hash=record_hash,
            external_id=external_id,
            snapshot_field_values=snapshot_field_values,
            catalog_item=catalog_item,
        )

    def _taxonomy_updates(
        self, values: dict, catalog_item: dict, market: dict, part: str
    ) -> list[dict]:
        """Build complete replacement values for changed, editable taxonomy attributes."""
        current = {row["attribute"]["attributeId"]: row for row in catalog_item["attributes"]}
        specs = None
        updates = []
        errors: dict[str, list[str]] = {}
        for key, proposed in values.items():
            row = current.get(key) or {}
            saved = [
                value for entry in row.get("chosenAttributeValues", []) for value in entry["value"]
            ]
            if proposed == saved:
                continue
            if not ((row.get("permission") or {}).get("canEdit") or {}).get("isAllowed"):
                LOGGER.info(
                    "Wayfair %s: not sending attribute %s (canEdit is not allowed)", part, key
                )
                continue
            # Fetch the catalog item's taxonomy only after finding an editable change.
            if specs is None:
                class_id = (catalog_item.get("class") or {}).get("classId")
                if not class_id:
                    raise general_export_error(f"Wayfair catalog item {part} has no class ID")
                specs = self.get_supported_attributes(class_id, market)
            spec = specs.get(key)
            if spec is None:
                errors[key] = ["Attribute is not in the Wayfair taxonomy for this class and market"]
                continue
            # The input can join choices with semicolons; Wayfair needs the full list.
            if (spec.get("valueFormat") or {}).get("datatype") == "MULTI_CHOICE":
                proposed = [
                    option.strip() for value in proposed for option in value.split(";") if option.strip()
                ]
            normalized = [str(self.normalize_attribute_value(value, spec)) for value in proposed]
            if normalized == saved:
                continue
            issues = [
                issue
                for value in normalized
                if (issue := self.describe_attribute_value_issue(key, value, spec))
            ]
            if issues or not normalized:
                errors[key] = issues or ["Attribute has no values"]
                continue
            updates.append({"attributeId": key, "value": normalized})
        if errors:
            raise structured_export_error(errors)
        return updates

    def _update_existing_product(self, record: dict, catalog_item: dict) -> list[str]:
        """Send item and image changes and report whether Wayfair applied them."""
        part = self.resolve_submission_product_id(record)
        market = self.resolve_market_context(record)
        values: dict[str, list[str]] = {}
        for attribute in record["attributes"]:
            key, value = attribute.get("attributeId"), attribute.get("value")
            if not key or not isinstance(value, (str, int, float)):
                raise general_export_error(
                    "Each update attribute requires an attributeId and a scalar value"
                )
            values.setdefault(str(key), []).append(str(value))

        # Name and images arrive as attributes but are not taxonomy updates.
        names = values.pop("core::productName", [])
        name = names[0].strip() if names else ""
        if names and (len(names) != 1 or not name):
            raise structured_export_error(
                {"core::productName": ["Expected one non-empty item name"]}
            )
        images = list(dict.fromkeys(values.pop("media::imageValue", [])))
        for image in images:
            try:
                url = urlsplit(image)
                if (
                    url.scheme in {"http", "https"}
                    and url.hostname
                    and not any(c.isspace() for c in image)
                ):
                    continue
            except ValueError:
                pass
            raise structured_export_error(
                {"media::imageValue": ["Expected a public HTTP(S) image URL"]}
            )

        # The supplier part number identifies the item; it is not a field to change.
        values.pop("core::supplierPartNumber", None)
        updates = self._taxonomy_updates(values, catalog_item, market, part)
        patch = {"supplierPartNumber": part}
        expected = set()
        if name:
            patch["itemName"] = name
            expected.add("ITEM_NAME")
        if updates:
            patch["attributes"] = {
                "taxonomyCategoryId": catalog_item["class"]["classId"],
                "ignoreWarnings": True,
                "updates": updates,
            }
            expected.add("ITEM_TAXONOMY_ATTRIBUTES")
        outcomes = []
        if expected:
            outcomes.append(
                self.update_catalog_item(
                    "updateMarketSpecificCatalogItems",
                    "UpdateMarketSpecificCatalogItemsInput",
                    {"marketContext": market, "catalogItemsToUpdate": [patch]},
                    expected,
                ),
            )
        # Media is global, so it needs a separate request without a market context.
        if images:
            outcomes.append(
                self.update_catalog_item(
                    "updateCatalogItemsMedia",
                    "UpdateCatalogItemsMediaInput",
                    {
                        "catalogItemsToUpdate": [
                            {"supplierPartNumber": part, "mediaUrl": image, "mediaType": "IMAGE"}
                            for image in images
                        ]
                    },
                    {"ITEM_MEDIA"},
                ),
            )
        if not outcomes:
            LOGGER.info("Wayfair %s: no editable changes to submit", part)
        return outcomes

    def clean_up(self) -> None:
        """Flush a trailing variant group (SDK calls this at end of stdin)."""
        try:
            self._flush_variant_batch()
        except Exception as e:
            self.logger.exception(
                "Error flushing buffered variant group on clean_up: %s", str(e)
            )
            for item in list(self._variant_batch):
                self.update_state(
                    self._product_error_state(
                        e,
                        record=item["record"],
                        external_id=item.get("external_id"),
                        record_hash=item.get("record_hash"),
                    ),
                    record=item["record"],
                )
            self._clear_variant_buffer()

    def _flush_variant_batch(self) -> None:
        """One ``submitV2`` for the open variant group; one bookmark per buffered SKU."""
        if not self._variant_batch:
            return

        batch = self._variant_batch
        group_key = self._variant_group_key
        # Clear before API call so a failed clean_up cannot submit the same SKUs twice.
        self._clear_variant_buffer()
        records = [item["record"] for item in batch]
        if len(records) < 2:
            err = general_export_error(
                f"Wayfair requires at least 2 new variant SKUs in the same addition request. "
                f"Group {group_key} has only 1 new SKU. Existing catalog SKUs are updated "
                f"separately and cannot count toward the minimum."
            )
            for item in batch:
                self.update_state(
                    self._product_error_state(
                        err,
                        record=item["record"],
                        external_id=item.get("external_id"),
                        record_hash=item.get("record_hash"),
                    ),
                    record=item["record"],
                )
            return

        LOGGER.info("Submitting variant group %s with %d SKU(s)", group_key, len(records))
        try:
            request_id, statuses = self.submit_records(records)
        except Exception as e:
            self.logger.exception(
                "Variant group submit failed for %s: %s", group_key, str(e)
            )
            for item in batch:
                self.update_state(
                    self._product_error_state(
                        e,
                        record=item["record"],
                        external_id=item.get("external_id"),
                        record_hash=item.get("record_hash"),
                    ),
                    record=item["record"],
                )
            return

        # Custom: map each poll row to a Singer bookmark (SDK assumes one row per upsert).
        indexed = index_submission_rows_by_supplier_part(statuses)
        for item in batch:
            record = item["record"]
            wayfair_product_id = self.resolve_submission_product_id(record)
            status_row = indexed.get(wayfair_product_id)
            if not status_row:
                self.update_state(
                    self._product_error_state(
                        FatalAPIError(
                            f"No submissionsV2 row for {wayfair_product_id} "
                            f"(requestId {request_id})"
                        ),
                        record=record,
                        external_id=item.get("external_id"),
                        record_hash=item["record_hash"],
                    ),
                    record=record,
                )
                continue

            if status_row.get("validationStatus") == "FAILED":
                errors = attribute_errors_from_status_row(
                    status_row,
                    format_flaw=self.format_validation_flaw,
                )
                self.update_state(
                    self._product_error_state(
                        structured_export_error(errors),
                        record=record,
                        external_id=item.get("external_id"),
                        record_hash=item["record_hash"],
                    ),
                    record=record,
                )
                continue

            state = {
                "success": True,
                "hash": item["record_hash"],
                "id": record["productId"],
                **self._bookmark_label(record),
            }
            if item.get("external_id"):
                state["externalId"] = item["external_id"]
            self.logger.info(
                "Variant group %s — product %s validated: %s",
                group_key,
                record["productId"],
                status_row.get("validationStatus"),
            )
            self.update_state(
                state,
                record=record,
                snapshot_field_values=item.get("snapshot_field_values"),
            )

    def _clear_variant_buffer(self) -> None:
        """Drop any buffered variant group after flush completes."""
        self._variant_batch = []
        self._variant_group_key = None

    @staticmethod
    def _bookmark_label(record: dict) -> dict:
        """Optional Plytix label for Hotglue exportDetails / process logs."""
        label = record.get("label")
        return {"label": str(label)} if label not in (None, "") else {}

    def _product_error_state(
        self,
        error: Exception,
        *,
        record: dict,
        external_id=None,
        record_hash: str | None = None,
    ) -> dict:
        """Failed bookmark with ``id`` set to ``productId`` (Products stream convention)."""
        identifiers = {}
        product_id = record.get("productId")
        if product_id not in (None, ""):
            identifiers["id"] = str(product_id)
        state = self._build_record_error_state(
            error,
            record=record,
            external_id=external_id,
            record_hash=record_hash,
            identifiers=identifiers,
        )
        state.update(self._bookmark_label(record))
        return state

    def _submit_single_record(
        self,
        record: dict,
        *,
        record_hash: str,
        external_id,
        snapshot_field_values,
        catalog_item: dict | None = None,
    ) -> None:
        """Create or update one product and record its outcome in Singer state."""
        outcomes = None
        try:
            if catalog_item is None:
                record_id, success, state_updates = self.upsert_record(record, {})
            else:
                outcomes = self._update_existing_product(record, catalog_item)
                record_id, success = record["productId"], True
                state_updates = {"is_updated": True} if "applied" in outcomes else {}
        except Exception as e:
            self.logger.exception(f"Upsert record error {str(e)}")
            state = self._product_error_state(
                e,
                record=record,
                external_id=external_id,
                record_hash=record_hash,
            )
            self.update_state(state, record=record)
            return

        if success:
            self.logger.info(f"{self.name} processed id: {record_id}")

        state = {
            "success": success,
            "hash": record_hash,
            **self._bookmark_label(record),
        }
        if record_id:
            state["id"] = record_id
        if external_id:
            state["externalId"] = external_id
        if state_updates and isinstance(state_updates, dict):
            state = dict(state, **state_updates)

        self.update_state(
            state,
            is_duplicate=outcomes == [],
            record=record,
            snapshot_field_values=snapshot_field_values,
        )
