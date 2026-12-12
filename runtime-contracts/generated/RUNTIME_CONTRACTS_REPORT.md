# SAHOOL Runtime Contract Inventory

> Static repository evidence only. This report does not prove live runtime behavior.

## Summary

- Services: **33**
- Health contract: **28**
- Readiness contract: **28**
- Metrics endpoint or instrumentation: **17**
- Tracing instrumentation: **5**
- Declared configuration/secrets: **31**
- Complete static contracts: **3**
- Live runtime verified: **0**

## Per-service completeness

| Service | Score | Health | Ready | Metrics | Tracing | Config |
|---|---:|:---:|:---:|:---:|:---:|:---:|
| actuator-service | 100.0% | ✓ | ✓ | ✓ | ✓ | ✓ |
| agriai-engine | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| ai_agronomist | 100.0% | ✓ | ✓ | ✓ | ✓ | ✓ |
| auth | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| decision-service | 71.4% | ✓ | ✓ | — | — | ✓ |
| edge-inference | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| erp-bridge | 71.4% | ✓ | ✓ | — | — | ✓ |
| field-management-service | 71.4% | ✓ | ✓ | — | — | ✓ |
| field-segmentation | 71.4% | ✓ | ✓ | — | — | ✓ |
| gis-workflow-service | 0.0% | — | — | — | — | — |
| guardrails-engine | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| indicators-service | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| knowledge-graph | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| local-ai-rag | 85.7% | ✓ | ✓ | — | ✓ | ✓ |
| mcp_servers | 71.4% | ✓ | ✓ | — | ✓ | ✓ |
| model-registry-adapter | 57.1% | ✓ | ✓ | — | — | ✓ |
| qdrant-seed | 28.6% | — | — | — | — | ✓ |
| rag-retrieval | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| raster-service | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| raster-tiler-service | 42.9% | — | — | ✓ | — | — |
| realtime-agent | 42.9% | — | — | — | — | ✓ |
| realtime-session | 71.4% | ✓ | ✓ | — | — | ✓ |
| remote-sensing-workspace-bff | 71.4% | ✓ | ✓ | — | — | ✓ |
| sahool-platform | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| sam2-inference | 71.4% | ✓ | ✓ | — | — | ✓ |
| scout-ingest-service | 71.4% | ✓ | ✓ | — | — | ✓ |
| soil-service | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| supervisor-agent | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| tts-service | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| vegetation-analysis-service | 100.0% | ✓ | ✓ | ✓ | ✓ | ✓ |
| video-processor | 71.4% | ✓ | ✓ | — | — | ✓ |
| weather-service | 85.7% | ✓ | ✓ | ✓ | — | ✓ |
| weather-signal-engine | 42.9% | — | — | — | — | ✓ |

## Interpretation

A missing static signal is a repository gap or an extraction limitation. A present signal is not production proof; live certification still requires observed responses, telemetry, and deployment evidence.
