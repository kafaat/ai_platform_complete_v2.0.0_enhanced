# Field change evidence

The authenticated field change endpoint screens aligned, quality-approved observations.
A time-series direction measures the first-to-last field mean (stable band ±0.02).
A cell is classified only on common support (default magnitude 0.10, severe 0.20).
Neither result establishes cause or authorizes irrigation.

## Review a pair

1. Request the two exact ISO days in chronological order through the existing field change API.
   Keep the same grid size for every read (MCP requests 16). Check the field, dates, source scenes,
   sensor, processing baseline, processing level, masks and current season records.
2. Use the returned comparison.pair_sha256. It binds the tenant, field, index, dates, grid
   identity, provenance and sampled values. Missing scene or algorithm identity, an unbound
   tenant, a repeated scene, or drone observations are ineligible for promotion.
3. Only a trusted reviewer with measured registration error and a documented phenology
   assessment may provision a review. Keep the underlying measurements and season evidence
   at the referenced lab record. Never infer zero error from equal grid transforms.
4. Configure RASTER_PAIR_REVIEWS_DIR as an absolute directory mounted read-only for Raster,
   outside upload and object-store paths. Only the review authority may write there.
   Atomically install a regular UTF-8 JSON file named after the digest with a .json suffix
   (maximum 8192 bytes). The two keys are pair_sha256 (same digest) and evidence (the
   ChangeComparisonEvidence object from raster_api_models.py). Use a non-secret opaque
   evidence_id of 1–128 ASCII letters, digits or characters from . _ : - .
5. Re-read the same pair. A reported_comparable screen requires common support of at
   least 60%, registration RMSE below 0.5 pixel, matching known sensor, baseline and
   processing level, and comparable phenology. Remove the review to withdraw it.
   Unset the directory to disable all review loading. No HTTP request can install a review.

The review mount is a trust boundary. Digests bind the observed representation, not a
signature over the raw satellite bytes. An absent review leaves a valid observation
available without promoting its comparability.

## Reports

For farm, field and season summaries and field sustainability, remove evidence_manifest
and encode the object with keys version, kind, tenant_id (string) and report (the remaining
response). Hash UTF-8 JSON with sorted keys, compact separators, literal Unicode and no NaN
using SHA-256. The result must equal report_sha256. The optional inputs_sha256 covers
the private sustainability inputs together with report_sha256 and can only be checked
with the same server inputs. The manifest declares unavailable asset digests explicitly.
