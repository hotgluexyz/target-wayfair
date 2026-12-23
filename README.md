# target-wayfair

`target-wayfair` is a Singer target for [Wayfair](https://www.wayfair.com/), writing product listings to the Wayfair Product Catalog API (GraphQL). Built with the [Hotglue Singer SDK](https://github.com/hotgluexyz/HotglueSingerSDK) for Singer Targets.

---

## Installation

```bash
pip install target-wayfair
```

Or from source:

```bash
pip install git+https://github.com/hotgluexyz/target-wayfair.git
```

---

## Configuration

| Field | Required | Description |
|---|---|---|
| `client_id` | Yes | OAuth2 client ID issued by Wayfair |
| `client_secret` | Yes | OAuth2 client secret issued by Wayfair |
| `supplier_id` | Yes | Wayfair supplier ID (sent as `X-SELECTED-SUPPLIER-ID` header) |
| `locale` | No | Market locale, default `en-US` |
| `country` | No | Market country enum, default `UNITED_STATES` |
| `brand` | No | Brand enum, default `WAYFAIR` |
| `is_sandbox` | No | When `true`, use the sandbox Product Catalog API (`api.wayfair.io/sandbox`). Set this for sandbox supplier credentials. |

hotglue may also pass `access_token`, `refresh_token`, and `expires_in` after an OAuth link in the UI. You do not need to set those manually.

**Client credentials** (manual or internal sandbox app):

```json
{
  "client_id": "your-client-id",
  "client_secret": "your-client-secret",
  "supplier_id": "12345",
  "is_sandbox": true
}
```

**Developer Portal OAuth** (hotglue connect; includes `refresh_token`):

```json
{
  "client_id": "vendor-…",
  "client_secret": "…",
  "supplier_id": "12345",
  "is_sandbox": true,
  "access_token": "…",
  "refresh_token": "…",
  "expires_in": 3600
}
```

---

## Authentication

Wayfair supports two OAuth 2.0 flows. The target picks the flow from config:

| Config | Flow | Token endpoint |
|---|---|---|
| No `refresh_token` | [Client credentials](https://developer.wayfair.io/posts/api-access-tokens) | `https://sso.auth.wayfair.com/oauth/token` (JSON body) |
| `refresh_token` present | Developer Portal authorization code (hotglue UI) | `https://partners.wayfair.com/auth/realms/Developer_Portal/protocol/openid-connect/token` (form body, refresh grant) |

Tokens are refreshed automatically when they are close to expiry. With `TargetWayfair.access_token_support`, jobs can also refresh via the hotglue accesstoken API before calling Wayfair locally.

Catalog requests use production `https://api.wayfair.io/v1/product-catalog-api/graphql` unless `is_sandbox` is `true`.

---

## Supported Streams

| Stream | Description |
|---|---|
| `Products` | Creates product listings and updates existing catalog items and images |

### Record format

Records use Wayfair attribute IDs so the target can work with any product category.

```json
{
  "productId": "YOUR-SKU-001",
  "classId": "12",
  "attributes": [
    {"attributeId": "core::supplierPartNumber", "value": "YOUR-SKU-001", "parentRank": 1, "rank": 1},
    {"attributeId": "core::productName", "value": "My Bed", "parentRank": 1, "rank": 1},
    {"attributeId": "price::wholesalePrice", "value": "199.99", "parentRank": 1, "rank": 1},
    {"attributeId": "shippingAndFulfillment::depth", "value": "12.0", "parentRank": 1, "rank": 1, "attributeInstance": 1}
  ],
  "marketContext": {"locale": "en-US", "country": "UNITED_STATES", "brand": "WAYFAIR"}
}
```

`marketContext` is optional; it defaults to the config values (or `en-US / UNITED_STATES / WAYFAIR`) when omitted.

`productId` is the Singer/Hotglue record key (for example, your Plytix SKU). The target looks up the product by `core::supplierPartNumber` when provided, or by `productId` otherwise.

### Addition

The target uses `productAddition.submitV2` only when the catalog lookup confirms there is no matching supplier part number. It sends standalone products one at a time and uses GraphQL variables to avoid inline query size limits.

In the Wayfair request, `productId` must match the supplier part number used for the lookup. The target also sets attribute `1` (Wayfair's class name) from the taxonomy based on `classId`, overwriting any value supplied for that attribute. `jobContext` is optional for standalone products.

The target polls `productAddition.submissionsV2` until every product finishes validation or fails submission. It matches results by supplier part number. Validation errors, submission failures and warnings on `media::imageValue` fail the affected record. Other warnings appear in the log. Success confirms validation and does not guarantee that the product is live.

### Update

When the target finds a matching part in the requested market, it uses the catalog item's class and sends updates for one product at a time.

- **Name and attributes:** `updateMarketSpecificCatalogItems` sends `core::productName` as `itemName`, along with changed, editable taxonomy attributes. The target logs fields it skips because `canEdit` is not allowed. Supply the full intended value list for each multi-select field you change. Omitted fields are left alone, and this mutation does not update group-level copy.
- **Images:** `updateCatalogItemsMedia` uploads or associates the public URLs supplied as `media::imageValue`. The target does not delete omitted images.

The target polls `statusOfUpdateRequest` and logs which properties Wayfair `applied` or `validated`, even if the same request also reports errors. A clean validation-only result counts as `success` without incrementing `updated`. If any requested change fails, the record counts as failed and its bookmark contains a structured error.

### Variant groups

List each variant group **contiguously** in the Singer stream. Group members share a `variantGrouping::groupReferenceId` and have a `variantGrouping::variantType` of `Primary Variant` or `Non-Primary Variant`. Products marked `Not Variant` or without a group reference are treated as standalone products.

The target batches new members of a group into one `productAddition.submitV2` request without chunking via `hasMoreProducts`. Wayfair requires at least two parts in a grouped addition request. Existing members are updated individually and do not count toward that minimum or split the pending batch for their group.

---

## Usage

```bash
# Pipe a tap's output directly into the target
tap-mydata --config tap_config.json | target-wayfair --config config.json

# Run a local sample file (standalone product)
cat sample_payload/valid_product.singer | target-wayfair --config .secrets/config.json

# Two-SKU variant group (Primary + Non-Primary, same groupReferenceId, contiguous records).
# Change productId / supplierPartNumber before sandbox if those SKUs already exist.
cat sample_payload/variant_group_two_skus.singer | target-wayfair --config .secrets/config.json
```

---

## Developer Resources

```bash
# Create virtual environment and install in editable mode
python -m venv .venv
.venv/bin/pip install -e . ruff pytest

# Verify the CLI
.venv/bin/target-wayfair --version
.venv/bin/target-wayfair --about

# Lint
.venv/bin/ruff check .

# Run tests (requires .secrets/config.json for live tests)
.venv/bin/pytest target_wayfair/tests/
```
