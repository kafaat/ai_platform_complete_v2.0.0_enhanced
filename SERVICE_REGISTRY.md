# SAHOOL Backend Service Registry

> Generated automatically from source code by `scripts/ci/generate_service_inventory.py`.
> Do not hand-edit counts; run the generator and commit the generated inventory files.
> Display labels are descriptive; architecture domains, IDs and kinds come from component_registry.json.

## Inventory summary

- Services discovered: **33**
- Python LOC discovered: **531,833**
- Routes discovered: **1215**
- Largest service concentration: **sahool-platform**
- Protected product decision: **MapHub default must be raw field satellite image / truecolor, not weather and not NDVI-only.**

## Service registry

| Service | Display domain | Component ID | Architecture domain | Kind | Python files | LOC | Tests | Routes | Main | Docker | Requirements | Risk |
|---|---|---|---|---|---:|---:|---:|---:|---|---|---|---|
| `actuator-service` | IoT Actuation | `actuator-service` | execution | service | 20 | 9825 | 8 | 10 | `services/actuator-service/main.py` | `services/actuator-service/Dockerfile` | `services/actuator-service/requirements.txt` | `normal` |
| `agriai-engine` | AI Advisor | `agriai-engine` | simulation-experimental | service | 21 | 3613 | 5 | 9 | `services/agriai-engine/main.py` | `services/agriai-engine/Dockerfile` | `services/agriai-engine/requirements.txt` | `normal` |
| `ai_agronomist` | AI Advisor | `ai_agronomist` | agents | service | 53 | 16362 | 2 | 15 | `services/ai_agronomist/main.py` | `services/ai_agronomist/Dockerfile` | `services/ai_agronomist/requirements.txt` | `normal` |
| `auth` | Identity & Access | `auth` | identity | service | 23 | 3372 | 2 | 29 | `services/auth/main.py` | `services/auth/Dockerfile` | `services/auth/requirements.txt` | `normal` |
| `decision-service` | Decision SoR | `decision-service` | decision-governance | service | 126 | 41741 | 98 | 76 | `services/decision-service/main.py` | `services/decision-service/Dockerfile` | `services/decision-service/requirements.txt` | `normal` |
| `edge-inference` | Edge Inference | `edge-inference` | edge | service | 15 | 3239 | 4 | 7 | `services/edge-inference/main.py` | `services/edge-inference/Dockerfile.arm64` | `services/edge-inference/requirements.txt` | `normal` |
| `field-management-service` | fields-internal | `field-management-service` | fields-internal | service | 31 | 7682 | 7 | 40 | `services/field-management-service/main.py` | `services/field-management-service/Dockerfile` | `services/field-management-service/requirements.txt` | `normal` |
| `field-segmentation` | Field Boundary AI | `field-segmentation` | fields-boundary | service | 5 | 1479 | 2 | 4 | `services/field-segmentation/main.py` | `services/field-segmentation/Dockerfile` | `services/field-segmentation/requirements.txt` | `normal` |
| `gis-workflow-service` | gis-publication | `gis-workflow-service` | gis-publication | tool_bundle | 22 | 1785 | 11 | 0 | `-` | `-` | `services/gis-workflow-service/requirements.txt` | `medium-runtime-contract-gap` |
| `guardrails-engine` | AI Safety & Governance | `guardrails-engine` | decision-governance | service | 15 | 2132 | 1 | 9 | `services/guardrails-engine/main.py` | `services/guardrails-engine/Dockerfile` | `services/guardrails-engine/requirements.txt` | `normal` |
| `indicators-service` | Vegetation Analytics | `indicators-service` | indicators | service | 12 | 3432 | 6 | 12 | `services/indicators-service/main.py` | `services/indicators-service/Dockerfile` | `services/indicators-service/requirements.txt` | `normal` |
| `knowledge-graph` | Knowledge Retrieval | `knowledge-graph` | knowledge | service | 4 | 1402 | 1 | 7 | `services/knowledge-graph/main.py` | `services/knowledge-graph/Dockerfile` | `services/knowledge-graph/requirements.txt` | `normal` |
| `local-ai-rag` | Knowledge Retrieval | `local-ai-rag` | knowledge | service | 3 | 1284 | 1 | 5 | `services/local-ai-rag/main.py` | `services/local-ai-rag/Dockerfile` | `services/local-ai-rag/requirements.txt` | `normal` |
| `mcp_servers` | Agent Tools | `mcp_servers` | agents-mcp | service | 14 | 2969 | 1 | 36 | `-` | `services/mcp_servers/Dockerfile` | `services/mcp_servers/requirements.txt` | `normal` |
| `model-registry-adapter` | decision-governance | `model-registry-adapter` | decision-governance | worker_adapter | 8 | 2014 | 3 | 0 | `-` | `services/model-registry-adapter/Dockerfile` | `-` | `medium-runtime-contract-gap` |
| `odoo-bridge` | ERP Integration | `erp-bridge` | erp-projection | service | 13 | 2717 | 2 | 11 | `services/odoo-bridge/main.py` | `services/odoo-bridge/Dockerfile` | `services/odoo-bridge/requirements.txt` | `normal` |
| `qdrant-seed` | knowledge | `qdrant-seed` | knowledge | init_job | 7 | 1441 | 2 | 0 | `-` | `services/qdrant-seed/Dockerfile` | `services/qdrant-seed/requirements.txt` | `medium-runtime-contract-gap` |
| `rag-retrieval` | Knowledge Retrieval | `rag-retrieval` | knowledge | service | 6 | 1011 | 1 | 5 | `services/rag-retrieval/main.py` | `services/rag-retrieval/Dockerfile` | `services/rag-retrieval/requirements.txt` | `normal` |
| `raster-service` | Imagery & Raster | `raster-service` | remote-sensing-truth | service | 333 | 68232 | 195 | 94 | `services/raster-service/main.py` | `services/raster-service/Dockerfile` | `services/raster-service/requirements.txt` | `critical-core-concentration` |
| `raster-tiler-service` | Imagery & Raster | `raster-tiler-service` | remote-sensing-truth | service | 2 | 231 | 1 | 2 | `services/raster-tiler-service/main.py` | `services/raster-tiler-service/Dockerfile` | `services/raster-tiler-service/requirements.txt` | `normal` |
| `realtime-agent` | realtime-voice-experimental | `realtime-agent` | realtime-voice-experimental | worker | 21 | 2753 | 11 | 0 | `services/realtime-agent/main.py` | `services/realtime-agent/Dockerfile` | `services/realtime-agent/requirements.txt` | `medium-runtime-contract-gap` |
| `realtime-session` | realtime-control-plane-experimental | `realtime-session` | realtime-control-plane-experimental | service | 17 | 2417 | 2 | 13 | `services/realtime-session/main.py` | `services/realtime-session/Dockerfile` | `services/realtime-session/requirements.txt` | `normal` |
| `remote-sensing-workspace-bff` | remote-sensing-workspace | `remote-sensing-workspace-bff` | remote-sensing-workspace | bff | 2 | 748 | 1 | 3 | `services/remote-sensing-workspace-bff/main.py` | `services/remote-sensing-workspace-bff/Dockerfile` | `services/remote-sensing-workspace-bff/requirements.txt` | `normal` |
| `sahool-platform` | Core Field Platform | `sahool-platform` | platform-core | service | 1339 | 285446 | 650 | 631 | `services/sahool-platform/api/main.py` | `services/sahool-platform/Dockerfile` | `-` | `critical-core-concentration` |
| `sam2-inference` | Field Boundary AI | `sam2-inference` | fields-boundary | service | 4 | 1645 | 1 | 4 | `services/sam2-inference/main.py` | `services/sam2-inference/Dockerfile` | `services/sam2-inference/requirements.txt` | `normal` |
| `scout-ingest-service` | ground-ingest | `scout-ingest-service` | ground-ingest | service | 21 | 7288 | 6 | 45 | `services/scout-ingest-service/main.py` | `services/scout-ingest-service/Dockerfile` | `services/scout-ingest-service/requirements.txt` | `normal` |
| `soil-service` | Soil Intelligence | `soil-service` | soil | service | 117 | 21303 | 64 | 64 | `services/soil-service/main.py` | `services/soil-service/Dockerfile` | `services/soil-service/requirements.txt` | `normal` |
| `supervisor-agent` | Agent Orchestration | `supervisor-agent` | agents | service | 29 | 7695 | 11 | 12 | `services/supervisor-agent/main.py` | `services/supervisor-agent/Dockerfile` | `services/supervisor-agent/requirements.txt` | `normal` |
| `tts-service` | Voice & Notifications | `tts-service` | media | service | 10 | 1595 | 1 | 8 | `services/tts-service/main.py` | `services/tts-service/Dockerfile` | `services/tts-service/requirements.txt` | `normal` |
| `vegetation-analysis-service` | Vegetation Analytics | `vegetation-analysis-service` | vegetation-interpretation | service | 57 | 11417 | 30 | 24 | `services/vegetation-analysis-service/main.py` | `services/vegetation-analysis-service/Dockerfile` | `services/vegetation-analysis-service/requirements.txt` | `normal` |
| `video-processor` | Video Processing | `video-processor` | media | service | 9 | 1477 | 1 | 11 | `services/video-processor/main.py` | `services/video-processor/Dockerfile` | `services/video-processor/requirements.txt` | `normal` |
| `weather-service` | Weather Intelligence | `weather-service` | weather-truth | service | 65 | 11651 | 39 | 29 | `services/weather-service/main.py` | `services/weather-service/Dockerfile` | `services/weather-service/requirements.txt` | `normal` |
| `weather-signal-engine` | Weather Intelligence | `weather-signal-engine` | weather-truth | worker | 2 | 435 | 0 | 0 | `services/weather-signal-engine/src/main.py` | `services/weather-signal-engine/Dockerfile` | `services/weather-signal-engine/requirements.txt` | `medium-runtime-contract-gap` |

## Architecture domain ownership matrix

| Domain | Services | Recommended ownership rule |
|---|---:|---|
| agents | `ai_agronomist`, `supervisor-agent` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| agents-mcp | `mcp_servers` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| decision-governance | `decision-service`, `guardrails-engine`, `model-registry-adapter` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| edge | `edge-inference` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| erp-projection | `odoo-bridge` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| execution | `actuator-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| fields-boundary | `field-segmentation`, `sam2-inference` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| fields-internal | `field-management-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| gis-publication | `gis-workflow-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| ground-ingest | `scout-ingest-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| identity | `auth` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| indicators | `indicators-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| knowledge | `knowledge-graph`, `local-ai-rag`, `qdrant-seed`, `rag-retrieval` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| media | `tts-service`, `video-processor` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| platform-core | `sahool-platform` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| realtime-control-plane-experimental | `realtime-session` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| realtime-voice-experimental | `realtime-agent` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| remote-sensing-truth | `raster-service`, `raster-tiler-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| remote-sensing-workspace | `remote-sensing-workspace-bff` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| simulation-experimental | `agriai-engine` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| soil | `soil-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| vegetation-interpretation | `vegetation-analysis-service` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |
| weather-truth | `weather-service`, `weather-signal-engine` | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |

## Governance rules

1. `SERVICE_REGISTRY.md`, `service_inventory.generated.json`, and `route_inventory.generated.json` are generated from code.
2. CI must fail when generated inventory differs from committed inventory.
3. Services with routes and zero tests are `high-zero-test-routes` until a smoke/contract test exists.
4. `docker-compose.v9.yml` is the only stack definition; the former alternates (`fixed`/`unified`/`light`) live in `docs/history/compose/`, and every other tracked compose file is a declared overlay/test stack/companion in `docs/architecture/compose_file_roster.json` (enforced by `scripts/ci/compose_roster_guard.py`).
5. `sahool-platform` hosts the Field Intelligence Backbone (see `docs/backend/ADR_V50_BACKEND_OWNERSHIP_AND_RAW_IMAGERY_DEFAULT.md`).
