# Soil spatial validation

## P2 clay diagnostic

Supply a shared validation_utm_epsg (32601–32660 or 32701–32760), a
validation_block_m chosen from local correlation range, and easting_m and
northing_m on each calibration sample in that UTM zone. Use independent
sampling locations. The caller is responsible for projection and field membership.
The diagnostic groups by square blocks, splits sorted blocks round-robin,
excludes adjacent training blocks, fits an additive clay correction on each
training subset and pools held-out errors in percentage points. At least
three train and three test samples per fold are required. The baseline uses
unadjusted particle estimates. Neither the displayed map nor P5 promotion
uses this experimental correction.

## P5 independent lab evidence

The default configuration blocks spatial promotion. The optional
SAHOOL_SOIL_CV_DIR must point to a read-only volume controlled by the independent
lab, consistent across replicas. Never accept uploads to this directory.
No database migration is required.

1. Have the lab train a separate fit per fold and retain the actual training
   field inventory, block geometry, projection, buffer policy and predictions.
   Verify the model version and each prediction against the held-out field.
   Store accepted out-of-fold records through the existing validation owner.
2. Compute spatial_validation.input_digest from the exact stored accepted
   FieldValidationRecord objects and model scope. Compare to spatial_input_sha256
   from the initial build. The digest includes labels and predictions.
3. After independent review, atomically install <digest>.json following
   spatial_validation.SpatialRun. Set input_sha256 to that digest, block_scheme
   to the reviewed policy identifier and field_blocks to the complete mapping
   of training and held-out field IDs to geographic block IDs. Each folds
   entry carries a unique fit_id and nonempty training_fields and held_out_fields
   arrays. See test_owner_spatial_run_replay for a synthetic example.
4. Rebuild the calibration and evaluate the returned owner artifact. The service
   verifies split membership, field and block separation, complete coverage,
   the file digest and recomputed owner metrics. A missing or replaced file
   blocks the old decision on re-evaluation. The legacy spatial_cv boolean
   remains untrusted. Check evaluated_metrics[].spatial_run_verified and reasons.
5. Remove the file to disable future evaluations for that run. Re-evaluation
   does not revoke prior deployments. Production approval remains separate.

This verifier trusts the lab for geographic assignment, actual model fitting
and the truth of its field inventories. It cannot infer those facts from error
metrics. Never generate an approval from the validation API response alone.
