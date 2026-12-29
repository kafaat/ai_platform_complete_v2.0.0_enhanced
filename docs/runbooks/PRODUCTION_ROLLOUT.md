# Production rollout and simulation

## Isolated rehearsal

Use Python 3.12, Docker, Bash and the test dependencies in a separate environment. From the repository root run

```bash
python -m pip install -r tests_v9/requirements-test.txt
bash scripts/qa/simulate_release.sh > /tmp/sahool-simulation.json
bash scripts/qa/simulate_release.sh --compose-db > /tmp/sahool-compose-simulation.json
```

The simulator creates PostGIS 16 (or the production Compose database image with --compose-db) and Redis 7 containers with random loopback ports. It uses its own credentials, synthetic field polygons and weather cells. It checks a failed forecast, tenant separation, a frost event, repeated processing, the cache, schema replay and recovery to a second database. It sends no commands to hardware. A nonzero exit invalidates the run. Never upload this output as certification evidence.

## Docker Compose rehearsal

For the actual service images and production Compose overrides, run the following on a local Linux Docker Engine with BuildKit, Docker Compose v2.24.4 or newer, Git, Python 3.12, pytest, PyYAML and OpenSSL. Allow space for Docker layers, especially with the vfs storage driver. The build downloads packages and images. Use the optional build CA only when required by a trusted package proxy.

```bash
python tests_v9/test_compose_rehearsal.py > /tmp/sahool-weather-rehearsal.json
# To require an exact clean checkout, store all output outside the repository.
python tests_v9/test_compose_rehearsal.py --expected-sha "$(git rev-parse HEAD)" > /tmp/sahool-commit-rehearsal.json
# Optional alternative with a corporate CA bundle mounted only during pip installation
python tests_v9/test_compose_rehearsal.py --build-ca /path/to/trust-bundle.pem
```

This command selects ten services and jobs. It generates a project name, isolated volumes, synthetic credentials, local certificates and a temporary HTTPS provider. It checks the merged networks and ports, preflight rejection of an unsuitable public provider, schema application, two tenants, a partial forecast, complete hourly data, Redis loss and recovery, and a second run after recreating the workers. It removes its project on exit. A zero exit and a complete JSON report are both required. Its image labels and results are for simulation only. This exercise uses a TLS-only Redis override. The normal v9 cache URL uses Redis ACLs over the internal network. The test does not establish encrypted Redis transport for a deployment.

The manual Production Readiness Report workflow runs the same rehearsals in its own job and archives the synthetic JSON separately. The Compose run checks the embedded revision, service and build ID of all four application containers. It sends 120 local requests, with six client threads, to the simulated weather endpoint. It requires 96 correct observations and 24 validation refusals with HTTP 422. The latency percentiles cover only the valid requests. They measure this synthetic dataset and host. Establish service objectives separately with representative clients and production-like infrastructure.

## Vector recovery

Run `python -m scripts.qa.simulate_qdrant` from the checkout root with Docker Compose and PyYAML installed. The simulator uses the pinned production Qdrant image, creates three synthetic vectors with crop payloads and an index, backs them up and removes the source. It restores from the retained bytes on a second empty instance with a different API key and verifies all points, schema and cleanup. Only random loopback ports are used. The reported duration covers the restore drill with checks and deletion, excluding container startup. Production recovery objectives require separate measurements with representative data.

The Qdrant workflow runs synthetic recovery in public repositories. Its staging artifact jobs require a private repository because they retain snapshot data. In a protected environment restrict artifact access, use a fresh empty directory per backup, encrypt stored snapshots and run the independent restore before accepting the backup. Never publish field or staging data in a public workflow.

## Docker Compose deployment sequence

Use the v9 and production files together. Keep all secrets in an operator-managed environment outside the checkout. Use an approved release, an isolated deployment host with backups, and reviewed TLS certificates and endpoint settings. Check that the Postgres process can read the public postgres/pg_hba.conf file even on a checkout created with umask 077. For file permissions use 0644 for this policy and 0600 for private keys. Never print interpolated Compose configuration to logs.

1. Before starting the stack, create three dedicated PostgreSQL login secrets with different random passwords. The role names are sahool_weather_reader, sahool_weather_writer and sahool_weather_overlay. They must have no memberships, ownership, privileged attributes or previous grants. Use NOINHERIT and NOBYPASSRLS. Configure WEATHER_SIGNAL_READER_DATABASE_URL and WEATHER_SIGNAL_WRITER_DATABASE_URL for every production Compose invocation. The optional weather-overlay profile also needs WEATHER_OVERLAY_DATABASE_URL. Use the corresponding role name in each URL, a percent-encoded password and the trusted database hostname. The in-stack format is `postgresql://ROLE:PASSWORD@sahool-postgres:5432/sahool?sslmode=verify-full&sslrootcert=/etc/sahool/postgres-ca/ca.pem`.
2. Set SAHOOL_ENV to production. Configure the forecast and archive HTTPS endpoints and any required commercial key. Supply all other required variables from .env.example, including the full TESTED_SHA, SAHOOL_BUILD_ID and pinned image references. Use a protected environment file without shell overrides from other projects. Keep the production overlay last. The local v9 file alone applies migrations on startup. The production overlay pins SAHOOL_MIGRATE_APPLY to zero and requires a complete schema. During HOLD stop after the configuration check. During an authorized inspection use the existing database and stop on any error. An absent migration requires a separately approved change window.

```bash
set -euo pipefail
stack=(docker compose --env-file "$SAHOOL_ENV_FILE" -f docker-compose.v9.yml -f docker-compose.production.yml)
"${stack[@]}" config --quiet
# Stop here during HOLD. The remaining steps require a separate release authorization.
test "${SCHEMA_INSPECTION_APPROVED:-0}" = 1
"${stack[@]}" run --no-deps --rm -e SAHOOL_MIGRATE_APPLY=0 sahool-migrate |
  grep 'SCHEMA_INSPECTION status=PASS read_only=true'
```

3. Using the database administrator's protected connection, provision the three fresh logins and set the approved tenant UUID list. The following command uses libpq settings for the intended database. Confirm the database target first. The transaction replaces the allowlist for all three weather roles on this database. Reapply after tenant changes and verify the resulting grants. The reader can see overlays for all tenants in this list. The writer and projection worker additionally use transaction-local tenant context.

```bash
psql -X -v ON_ERROR_STOP=1 -v weather_tenants="$APPROVED_TENANT_UUIDS" -f scripts/deploy/weather_roles.psql
```

4. Supply WEATHER_OVERLAY_PLAN as a JSON array with up to 500 unique tenant and field pairs. One example is `[{"tenant":"74929236-90e4-45e5-8ec4-c02486ed822a","field":"field-1","source":"approved-grid"}]`. Replace the sample values with assigned records. The grid feed described below must already be running. Start the selected services first in staging. Leave this profile disabled when a separate scheduler is responsible for projection.

```bash
"${stack[@]}" --profile weather-overlay config --quiet
"${stack[@]}" --profile weather-overlay up -d --build sahool-weather-service sahool-weather-overlay-worker sahool-weather-signal-engine
"${stack[@]}" --profile weather-overlay ps -a
"${stack[@]}" exec -T sahool-weather-service curl -fsS http://127.0.0.1:8000/readyz
```

5. Verify the readiness JSON status is ready, the cache backend is redis, the upstream probe is healthy, each field is current and there is no increase in failed assignments. Check that the expected tenant sees the signal only once. The API retains HTTP 200 for degraded status. On failure stop the affected workers and inspect the projection status and migration logs before retrying. Keep persistent volumes intact. Revert application images only after checking database compatibility. Restore data only from an approved backup following the recovery plan.

The Compose preflight does not establish runtime certification or perform the signed chart admission described below. Do not connect simulated inputs to real actuators.

## Hourly grid import

The optional `weather-import` profile is a one-shot job. Before the first import, use an administrative session to register the complete source in `public.weather_grid` in a single transaction. Each row needs a unique grid_id, a source name, a positive resolution_deg and matching WGS84 lat, lon and geom. Construct geom with `ST_SetSRID(ST_MakePoint(lon,lat),4326)`. Keep each source grid fixed and use a new source and new IDs for changes. Grid data is shared across tenants. Do not include tenant, field or personal information.

Provision a separate fresh `sahool_weather_grid` login, without role memberships or privileged attributes. Use the protected libpq settings from step 3 and the same Compose array as above. Configure WEATHER_GRID_DATABASE_URL with this login using the verified TLS format above and set WEATHER_GRID_SOURCE to the approved source. Both settings belong in the external env file. The operator controls the source and scheduler. The login can read shared grids and insert observations across sources, so isolate its credentials from all provider clients.

```bash
psql -X -v ON_ERROR_STOP=1 -f scripts/deploy/weather_grid.psql
"${stack[@]}" --profile weather-import build sahool-weather-grid-import
# After the successful migration and registration, run once per UTC issue.
"${stack[@]}" --profile weather-import run --rm -T --no-deps sahool-weather-grid-import < "$APPROVED_GRID_JSON"
```

The job accepts one UTF-8 JSON object up to 8 MiB. It requires these fields.

- `source` must match WEATHER_GRID_SOURCE. Source and grid_id start with an ASCII letter or digit, followed by up to 127 letters, digits, dots, hyphens, colons or underscores.
- `issued` uses the current database UTC hour in `YYYY-MM-DDTHH:00:00Z` form.
- `cells` is an array with every registered centre for the source, between 1 and 1,000 entries. Each contains `grid_id`, numeric `lat` and `lon`, and `hours` with exactly 24 entries starting at the issue hour.
- Each hourly entry contains `time` in the same UTC format plus seven JSON numbers. Provide `temperature_2m_c`, `humidity_percent`, `wind_speed_10m_ms`, `precipitation_mm`, `precipitation_probability` in percent, `et0_mm` and `delta_t_c`. Convert provider data to these units upstream. Use hourly depths, never cumulative totals. The importer accepts only the control member.

The JSON result reports cells, observations and inserted rows. Exact replays return zero inserted rows. A nonzero exit blocks publication of the batch. Inspect the protected source for omissions, changes or stale data before retrying. The Compose rehearsal uses `sample_feed` in `tests_v9/test_compose_rehearsal.py` as an executable format example. It tests two cells, an incomplete prior feed, conflict rollback and idempotent replay. Do not send synthetic files to a production database.

## Weather data

Apply v339 before updating the signal reader. Old rows have unknown denominators and remain ineligible. Use the hourly job above or a trusted equivalent to populate the v74 weather_grid and weather_forecasts tables. For each confirmed field and hourly source run the following from a checkout with asyncpg installed. Supply WEATHER_OVERLAY_DATABASE_URL through the job secret store. Use an ordinary restricted database role with access to its fields and inputs and permission to read and insert overlays, and to update the computed columns listed in `scripts/deploy/weather_roles.psql`. Reapply that script before starting this version of the writer or the overlay worker: without the update grant every write fails, first inserts included. Do not use the jobs or owner role.

```bash
PYTHONPATH=services/sahool-platform:. python services/weather-service/overlay_writer.py \
  "$TENANT_UUID" "$FIELD_ID" "$GRID_SOURCE" "$ISSUED_UTC"
```

ISSUED_UTC must represent the current UTC hour with offset. The writer requires 24 consecutive lead times starting at the issue time, control member zero, complete hourly observations in metric units, and grid centres inside the field polygon. Each grid identifier must correspond to one location. Depth is averaged across the matching centres and summed over time. This assumes equally representative samples. The calculation does not establish areal coverage. Use only sources whose first lead time and units match this contract. The first batch for a field and hour wins, unless the field boundary changes. The writer then computes the same issue again for the new boundary, in the same row, and reports `inserted`. The old signals go only with the next signal cycle. From then until the new overlay is read, the field has no signal from this engine, so run the writer again after a boundary edit or use the polling worker. Handle corrections upstream before publication.

Monitor exit codes, age of each field's last successful overlay, missing fields and no-data cycle reports. Do not interpret missing signals as safe conditions. The provider adapter, source licence and choice of scheduler are deployment inputs. Check device delivery separately. If push is enabled but FCM is unavailable, JetStream retries unfinished events up to the agent limit then uses the dead-letter channel. Intentionally disabled push remains record-only. Previously acknowledged receipts have no replay payload. Do not bulk-resend historical alerts.

## Certification and Helm

1. Use an immutable release checkout and publish the corresponding images. Verify provenance and compatibility of their repository digests, including the migration image, before approving the release specification. Provision database roles, TLS, all chart Secrets, farm grants, specialist assignments and allowed egress. Test rollback and restore first.
2. Configure the manual Production Certification Blockers workflow on the release commit. Set WEATHER_REDIS_INTEGRATION_URL as a secret for a dedicated TLS Redis test instance. Supply a rediss URL whose hostname matches a certificate trusted by the runner. The collector enforces certificate and hostname checks and verifies the exact live test name in the JUnit report. Set WEATHER_READYZ_URL, EDGE_READYZ_URL and SAM2_READYZ_URL as HTTPS Actions variables pointing at the trusted staging services for that commit. Build both inference images with SAHOOL_GIT_SHA and SAHOOL_BUILD_ID. The collector requires immutable build identity in the same response as the measurements. Confirm that the reported commit for all three replicas matches the certification workflow. Stage the weather image by its exact Helm digest. Its build ID must be `gha-image-<run>-<attempt>-weather-service`. The release reader compares that observation with the signing certificate's run and attempt for both the provenance and the SBOM of the selected digest. A rebuild from the same commit requires a fresh measurement. The inference services are external to this chart and are checked by commit and model digests. Weather readiness must report both Redis namespace checks as successful. Configure APPROVED_MODEL_DIGESTS as JSON mapping pest_detect, yield_estimate and sam2 to independently approved lowercase SHA-256 values. Each must match the service's observed weight digest. Require the full CI run, the locks and guard results for the same commit. Archive the signed evidence tarball outside the checkout. These checks establish provisioning. Separately exercise known input/output examples and field accuracy before enabling recommendations.
3. Prepare a JSON file outside the repository. Use the full git commit in commit and the real TLS hostname in host. Set migration to verify for a previously migrated database, or apply only for an approved migration window. Both modes require a complete schema probe. Check roles, functions and indexes separately. Choose explicit boolean specialtyEnforce and farmScopeEnforce values. If either is false, document the approved exception under its name in policyExceptions. Set OPEN_METEO_FORECAST_URL and OPEN_METEO_ARCHIVE_URL to the licensed HTTPS endpoints. For the commercial provider, weatherSecret names the Kubernetes Secret whose value key holds the key. Do not put credentials in this file.
4. Run Runtime Image Provenance from the same commit as source_sha. Start images with its helm-images.json and add gateway using the exact pinned sahool-nginx image from docker-compose.production.yml. Keep the input under deployment change control. Authenticate to GHCR and GitHub before running the entrypoint. It verifies both the provenance and the CycloneDX attestation for every application and migration image against this commit. The upstream gateway uses the separately pinned Nginx digest. Confirm that the cluster can pull these images.
5. In a clean checkout with a trusted Kubernetes context and a GitHub CLI supporting attestation verification, set SAHOOL_RELEASE_SPEC and SAHOOL_CERTIFICATION_PACK to those absolute paths. The production entrypoint is scripts/deploy/deploy_production.sh. It requires a valid signature from the certification workflow on this commit and all five verified records. The raw Helm values contain a placeholder hostname for linting. Direct Helm or Compose commands do not perform this release admission. The Helm migration hook runs before the upgrade. Helm rollback cannot undo database changes.
6. Verify runtime commit identity, API probes and the restricted DB role with scripts/release/production_readiness_orchestrator.py on a separate staging checkout. Use --expected-sha, --probe-config and --require-certified with DATABASE_URL set securely. Confirm backups, cross-tenant isolation, two farms, assignment checks, alert delivery and load targets. Stop rollout if any acceptance result is missing.

## Outstanding domain validation

Form acceptance now reports practice_projection as not_projected. An accepted form documents submission only. Obtain an approved mapping per form version, units and outcome before deriving a practice. Daily estimates based on the monthly SCS relation are labelled daily_rain_using_monthly_scs. Confirm with measurements and an agronomist before using them in automated irrigation.
