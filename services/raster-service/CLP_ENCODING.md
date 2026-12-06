# Explicit cloud-probability encoding

`POST /v1/process` and batch requests that map a `clp` band must also declare
`bands.clp_encoding`. The same requirement applies even if cloud masking is
disabled for that request: the declared band mapping must remain reproducible.
An absent or unknown encoding is a validation error (HTTP 422), not an invitation
to infer units from the largest value in the image. Existing SCL-only requests
need no new field.

| Encoding | Stored probability range | Value at the 40% cloud threshold |
| --- | --- | --- |
| `unit_interval` | 0..1 | 0.40 |
| `percent` | 0..100 | 40 |
| `uint8_255` | 0..255 | 102 |

Example for a raster whose third band contains percentages:

```json
{
  "tenant_id": "your-tenant",
  "raster_url": "your-existing-raster-url",
  "indicator": "ndvi",
  "source_format": "sentinel2_l2a",
  "bands": {"red": 1, "nir": 2, "clp": 3, "clp_encoding": "percent"}
}
```

The caller selects the encoding from the provider/product metadata. For example,
[Sentinel Hub CLP](https://docs.sentinel-hub.com/api/latest/data/sentinel-2-l2a/)
uses probability multiplied by 255; it is not the same encoding as a percentage
product. The processor normalizes once to 0..1 and masks probabilities **at or
above 0.40**. A one-percent pixel stays clear even if every other pixel in its
image also has a low probability.

## NoData and quality accounting

A numeric zero is a valid zero-percent probability unless its raster mask marks
it as NoData. Raster-masked samples, NaN, infinity, and values outside the declared
range are masked from the derived image and excluded from the cloud-percentage
denominator. They do not count as either a clear observation or a cloudy one.
When a CLM supplement is present, its native NoData value 255 also invalidates
the corresponding CLP observation, including CLP=0. An entirely unavailable CLP
band produces no measured cloud percentage; an image with no valid output pixels
is rejected by the existing raster quality gate.

The actual source raster mask is retained when reading CLP, including during
field clipping. SCL classes and the existing SCL-only path are unchanged.

## Reproducibility

The encoding travels with `ProcessRequest.bands` into the validated product,
processing configuration digest, stored band mapping, and provenance hash.
An absent optional encoding is omitted from serialization so existing SCL-only
configuration identities do not change. Products that actually used the explicit
CLP contract carry `qa_mask_version=sentinel2_scl/2`; SCL-only products retain
`sentinel2_scl/1`.

`GET /v1/imagery/quality/policy` reports the accepted encodings and a normalized
threshold of 0.40. Callers migrating from the previous implicit convention must
declare their product's units; there is no automatic legacy encoding fallback.
