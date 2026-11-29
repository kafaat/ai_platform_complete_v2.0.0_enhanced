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
| **Open-Meteo** | Weather forecast, archive, ET0, WOFOST weather inputs | Supports `OPEN_METEO_COMMERCIAL_MODE=1`, `OPEN_METEO_API_KEY` (sent only to an https `customer-*.open-meteo.com` host; one policy in `shared/open_meteo_policy.py`), and custom/self-hosted `OPEN_METEO_FORECAST_URL` / `OPEN_METEO_ARCHIVE_URL` / `OPEN_METEO_GEOCODING_URL`. See [`docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md`](./docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md). |
| **Sentinel Hub / Planetary Computer** | Satellite NDVI/NDWI/EVI & raster products | Configured via environment credentials; never hardcoded. |
| **WOFOST-RUE / FAO-56** | Crop growth & water balance modeling | Above-Ground Biomass (`AGB`) estimates remain experimental until regional field calibration is completed. |

## Quick Start (Local Development)

```bash
# 1. Copy environment template and configure required secrets/URLs
cp .env.example .env

# 2. Start core infrastructure and services via Docker Compose
docker compose -f docker-compose.v9.yml up -d

# 3. Bootstrap PostgreSQL/PostGIS migrations (recorded in public.schema_migrations)
bash migrations/bootstrap_postgres.sh

# 4. Run frontend dev server
cd frontend && npm ci && npm run dev
```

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
