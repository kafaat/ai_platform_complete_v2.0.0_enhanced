# Production rollout and simulation

## Isolated rehearsal

Use Python 3.12, Docker, Bash and the test dependencies in a separate environment. From the repository root run

```bash
python -m pip install -r tests_v9/requirements-test.txt
bash scripts/qa/simulate_release.sh > /tmp/sahool-simulation.json
bash scripts/qa/simulate_release.sh --compose-db > /tmp/sahool-compose-simulation.json
```

The simulator creates PostGIS 16 (or the production Compose database image with --compose-db) and Redis 7 containers with random loopback ports. It uses its own credentials, synthetic field polygons and weather cells. It checks a failed forecast, tenant separation, a frost event, repeated processing, the cache, schema replay and recovery to a second database. It sends no commands to hardware. A nonzero exit invalidates the run. Never upload this output as certification evidence.

## Weather data

Apply v339 before updating the signal reader. Old rows have unknown denominators and remain ineligible. A trusted grid importer must populate the v74 weather_grid and weather_forecasts tables. For each confirmed field and hourly source run the following from a checkout with asyncpg installed. Supply WEATHER_OVERLAY_DATABASE_URL through the job secret store. Use an ordinary restricted database role with access to its fields and inputs and permission to read and insert overlays. Do not use the jobs or owner role.

```bash
PYTHONPATH=services/sahool-platform:. python services/weather-service/overlay_writer.py \
  "$TENANT_UUID" "$FIELD_ID" "$GRID_SOURCE" "$ISSUED_UTC"
```

ISSUED_UTC must represent the current UTC hour with offset. The writer requires 24 consecutive lead times starting at the issue time, control member zero, complete hourly observations in metric units, and grid centres inside the field polygon. Each grid identifier must correspond to one location. Depth is averaged across the matching centres and summed over time. This assumes equally representative samples. The calculation does not establish areal coverage. Use only sources whose first lead time and units match this contract. The first batch for a field and hour wins. Handle corrections upstream before publication.

Monitor exit codes, age of each field's last successful overlay, missing fields and no-data cycle reports. Do not interpret missing signals as safe conditions. The external importer, scheduler and source licence are deployment inputs. Check device delivery separately. If push is enabled but FCM is unavailable, JetStream retries unfinished events up to the agent limit then uses the dead-letter channel. Intentionally disabled push remains record-only. Previously acknowledged receipts have no replay payload. Do not bulk-resend historical alerts.

## Certification and Helm

1. Use an immutable release checkout and publish the corresponding images. Verify provenance and compatibility of their repository digests, including the migration image, before approving the release specification. Provision database roles, TLS, all chart Secrets, farm grants, specialist assignments and allowed egress. Test rollback and restore first.
2. Configure the manual Production Certification Blockers workflow on the release commit. Set WEATHER_REDIS_INTEGRATION_URL as a secret for a dedicated TLS Redis test instance. Set WEATHER_READYZ_URL, EDGE_READYZ_URL and SAM2_READYZ_URL as HTTPS Actions variables pointing at the trusted staging services for that commit. Configure APPROVED_MODEL_DIGESTS as JSON mapping pest_detect, yield_estimate and sam2 to independently approved lowercase SHA-256 values. Each must match the service's observed weight digest. Require the full CI run, the locks and guard results for the same commit. Archive the signed evidence tarball outside the checkout. These checks establish provisioning. Separately exercise known input/output examples and field accuracy before enabling recommendations.
3. Prepare a JSON file outside the repository. Use the full git commit in commit and the real TLS hostname in host. Set migration to verify for a previously migrated database, or apply only for an approved migration window. Both modes require a complete schema probe. Check roles, functions and indexes separately. Choose explicit boolean specialtyEnforce and farmScopeEnforce values. If either is false, document the approved exception under its name in policyExceptions. Set OPEN_METEO_FORECAST_URL and OPEN_METEO_ARCHIVE_URL to the licensed HTTPS endpoints. For the commercial provider, weatherSecret names the Kubernetes Secret whose value key holds the key. Do not put credentials in this file.
4. Run Runtime Image Provenance from the same commit as source_sha. Start images with its helm-images.json and add gateway using the exact pinned sahool-nginx image from docker-compose.production.yml. Keep the input under deployment change control. Authenticate to GHCR and GitHub before running the entrypoint. It verifies both the provenance and the CycloneDX attestation for every application and migration image against this commit. The upstream gateway uses the separately pinned Nginx digest. Confirm that the cluster can pull these images.
5. In a clean checkout with a trusted Kubernetes context and a GitHub CLI supporting attestation verification, set SAHOOL_RELEASE_SPEC and SAHOOL_CERTIFICATION_PACK to those absolute paths. The production entrypoint is scripts/deploy/deploy_production.sh. It requires a valid signature from the certification workflow on this commit and all five verified records. The raw Helm values contain a placeholder hostname for linting. Direct Helm or Compose commands do not perform this release admission. The Helm migration hook runs before the upgrade. Helm rollback cannot undo database changes.
6. Verify runtime commit identity, API probes and the restricted DB role with scripts/release/production_readiness_orchestrator.py on a separate staging checkout. Use --expected-sha, --probe-config and --require-certified with DATABASE_URL set securely. Confirm backups, cross-tenant isolation, two farms, assignment checks, alert delivery and load targets. Stop rollout if any acceptance result is missing.

## Outstanding domain validation

Form acceptance now reports practice_projection as not_projected. An accepted form documents submission only. Obtain an approved mapping per form version, units and outcome before deriving a practice. Daily estimates based on the monthly SCS relation are labelled daily_rain_using_monthly_scs. Confirm with measurements and an agronomist before using them in automated irrigation.
