# SAHOOL — Agricultural Intelligence & Operations Platform (منصّة سهول)

> **Canonical release identifier:** see [`VERSION`](./VERSION) (currently Phase 12 production candidate).  
> **Architecture & live operational index:** [`SERVICE_REGISTRY.md`](./SERVICE_REGISTRY.md) · [`sahool-brain/index.md`](./sahool-brain/index.md) · [`docs/runbooks/GUARD_CATALOGUE.md`](./docs/runbooks/GUARD_CATALOGUE.md)

## Overview

SAHOOL is a multi-tenant agricultural decision, monitoring, and field-operations platform built around:

- **Backend core (`services/sahool-platform/`)**: FastAPI modular monolith with domain routers under `api/routers/`, RBAC (`core/authorization.py`), PostgreSQL/PostGIS with Row-Level Security (`sahool_app` `NOBYPASSRLS` vs. background `sahool_jobs`), Redis cache/rate-limiting, and NATS/JetStream transactional outbox.
- **Microservices (`services/`)**: 33 services including `weather-service` (FAO-56 ET0/GDD/VPD), `raster-service` (Sentinel-2 / GIS), `decision-service`, `auth`, `guardrails-engine`, `actuator-service`, `field-intelligence`, `notification-agent`, and MCP servers (`services/mcp_servers/`).
- **Web frontend (`frontend/`)**: React + TypeScript + Vite SPA with RTL Arabic UI, interactive FieldView map center, progressive-disclosure navigation (`NavRail` hides `alpha`/preview screens by default while preserving deep links), and Vitest + Playwright suites.
- **Mobile app (`mobile/sahool_app/`)**: Flutter (`ar-YE` default locale, offline banner, iOS 15.5+ deployment target, field scouting & IoT flows).

## Data Sources & Commercial Readiness

| Source | Usage | Notes |
|---|---|---|
| **Open-Meteo** | Weather forecast, archive, ET0, WOFOST weather inputs | **The free, keyless API is restricted by Open-Meteo's terms to non-commercial use, and the default URLs still point at the free hosts.** Commercial use needs a keyed subscription or a self-hosted instance: set `OPEN_METEO_COMMERCIAL_MODE=1`, `OPEN_METEO_API_KEY`, and custom/self-hosted `OPEN_METEO_FORECAST_URL` / `OPEN_METEO_ARCHIVE_URL`. The decision is pending with the owner: [`docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md`](./docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md). |
| **Sentinel Hub / Planetary Computer** | Satellite NDVI/NDWI/EVI & raster products | Configured via environment credentials; never hardcoded. |
| **WOFOST-RUE / FAO-56** | Crop growth & water balance modeling | Above-Ground Biomass (`AGB`) estimates remain experimental until regional field calibration is completed. |
| **AGB Random Forest** (uncalibrated research experiment) | Above-Ground Biomass (`AGB`) estimates | Default training in [`random_forest/agb_model.py`](./random_forest/agb_model.py) generates synthetic data locally, and its training metrics are computed on the same samples used for fitting, so they do not measure prediction accuracy on a new field. Outputs are tagged `research_only` and disclose their training provenance; confidence, prediction intervals and `model_accuracy` stay non-numeric until independent validation and calibration exist. The figures previously attributed to "Plant Methods 2023" (`R² = 0.89`, `RMSE = 9.1 t/ha`, kept only as `LEGACY_PAPER_REFERENCE` with `status: unverified_reference` in `random_forest/agb_model.py`) are an unverified inherited reference, not a measurement of this local model. Contract and tests: [`tests_v9/test_agb_research_provenance.py`](./tests_v9/test_agb_research_provenance.py). |

## Quick Start (Local Development)

To run the isolated Docker Compose weather and database scenario, see the [rehearsal and production configuration steps](docs/runbooks/PRODUCTION_ROLLOUT.md#docker-compose-rehearsal). The rehearsal creates temporary credentials and publishes no ports.

```bash
# 1. Copy environment template and configure required secrets/URLs
cp .env.example .env

# 2. Start core infrastructure and services via Docker Compose
docker compose -f docker-compose.v9.yml up -d

# 3. Verify the in-stack migration job finished successfully.
docker compose -f docker-compose.v9.yml logs sahool-migrate

# 4. Run frontend dev server
cd frontend && npm ci && npm run dev
```

For a separate disposable database, use an unused port and a dedicated container name.
The bootstrap refuses to replace any existing container. It does not update the Compose database.

```bash
PG_CONTAINER=sahool-disposable-dev PGPORT=55432 bash migrations/bootstrap_postgres.sh
```

The bootstrap needs Bash, Docker, a free loopback port and an exported `INGEST_DB_PASSWORD`.
Use distinct owner, application and jobs credentials. The dedicated Platform accounts remain
NOLOGIN unless their own `PLATFORM_DB_PASSWORD` and `PLATFORM_JOBS_DB_PASSWORD` are supplied.
Migration starts only after the final server accepts TCP and returns 1 for a query against
the selected database. The local bootstrap does not maintain a schema migration journal.
Use the existing Compose migrator for Platform upgrades. Decision-service has its own database
and checksum journal, managed separately by `services/decision-service/migration_runner.py`.
Its schema changes require explicit enablement. The optional upgrade tests in
`tests_v9/test_bootstrap_final_server.py` require `P1_DISPOSABLE_CLUSTER_URL` pointing to
the freshly bootstrapped loopback test database with CREATEDB.

## Verification & Quality Gates

Before pushing any change, run the repository preflight and targeted test suites (see [`CLAUDE.md`](./CLAUDE.md) and [`docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md`](./docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md)):

```bash
# Fast static & governance preflight
bash scripts/ci/preflight.sh --fast

# Python unit test suite
pytest -m unit

# Frontend checks
cd frontend && npm run typecheck && npm run lint && npm run test:ci && npm run build
```

## Documentation & Knowledge Base

- **Agent & contributor rules:** [`CLAUDE.md`](./CLAUDE.md)
- **CI gates & pre-push protocol:** [`docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md`](./docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md)
- **Generated guard catalogue:** [`docs/runbooks/GUARD_CATALOGUE.md`](./docs/runbooks/GUARD_CATALOGUE.md)
- **Knowledge Brain (gaps, decisions, hot context):** [`sahool-brain/index.md`](./sahool-brain/index.md)
