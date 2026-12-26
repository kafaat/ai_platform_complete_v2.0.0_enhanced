// AUTO-GENERATED from platform_catalog.generated.json — do not edit by hand.
// Regenerate: python scripts/architecture/build_platform_catalog.py
// Drift guard (--check) blocks divergence from the deterministic compiler.
// Honesty: `wired`/`tested` are static-derived; configured/activated are
// runtime-only and NEVER asserted here — the UI must degrade on live /readyz.

export interface CatalogComponent {
  id: string;
  type: string;
  domain: string;
  wired: boolean | null;
  wiringDisposition: string | null;
  tested: boolean | null;
  capabilityCount: number;
}

export const PLATFORM_CATALOG_FINGERPRINT = '2b945412e989971e06e3e71754a9428d9f94063ac45c734366a682670ea6b811';

export const PLATFORM_CATALOG_COUNTS = {
  "backend_components": 33,
  "capabilities": 860,
  "capabilities_approval_gated": 6,
  "capabilities_field_scoped": 102,
  "capabilities_idempotent": 83,
  "capabilities_season_scoped": 10,
  "capabilities_tenant_scoped": 482,
  "components": 37,
  "cross_service_duplicate_method_paths": 12,
  "duplicate_groups_classified": 12,
  "indicator_products": 34,
  "ownership_conflicts": 0,
  "route_rows": 1213,
  "ui_waivers": 55,
  "unique_method_path": 1089
} as const;

export const PLATFORM_CATALOG_COMPONENTS: CatalogComponent[] = [
  {
    "capabilityCount": 5,
    "domain": "execution",
    "id": "actuator-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 5,
    "domain": "simulation-experimental",
    "id": "agriai-engine",
    "tested": true,
    "type": "service",
    "wired": false,
    "wiringDisposition": "intentional-unconsumed"
  },
  {
    "capabilityCount": 12,
    "domain": "agents",
    "id": "ai_agronomist",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 23,
    "domain": "identity",
    "id": "auth",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 67,
    "domain": "decision-governance",
    "id": "decision-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 3,
    "domain": "edge",
    "id": "edge-inference",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 8,
    "domain": "erp-projection",
    "id": "erp-bridge",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 10,
    "domain": "fields-internal",
    "id": "field-management-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 1,
    "domain": "fields-boundary",
    "id": "field-segmentation",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "user-interface",
    "id": "frontend",
    "tested": null,
    "type": "frontend",
    "wired": null,
    "wiringDisposition": null
  },
  {
    "capabilityCount": 0,
    "domain": "gis-publication",
    "id": "gis-workflow-service",
    "tested": true,
    "type": "tool_bundle",
    "wired": null,
    "wiringDisposition": "standalone-job"
  },
  {
    "capabilityCount": 5,
    "domain": "decision-governance",
    "id": "guardrails-engine",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 5,
    "domain": "indicators",
    "id": "indicators-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 3,
    "domain": "knowledge",
    "id": "knowledge-graph",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 2,
    "domain": "knowledge",
    "id": "local-ai-rag",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 11,
    "domain": "agents-mcp",
    "id": "mcp_servers",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "user-interface",
    "id": "mobile",
    "tested": null,
    "type": "mobile",
    "wired": null,
    "wiringDisposition": null
  },
  {
    "capabilityCount": 0,
    "domain": "decision-governance",
    "id": "model-registry-adapter",
    "tested": true,
    "type": "worker_adapter",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "notifications",
    "id": "notification-agent",
    "tested": null,
    "type": "worker",
    "wired": null,
    "wiringDisposition": null
  },
  {
    "capabilityCount": 0,
    "domain": "knowledge",
    "id": "qdrant-seed",
    "tested": true,
    "type": "init_job",
    "wired": null,
    "wiringDisposition": "standalone-job"
  },
  {
    "capabilityCount": 2,
    "domain": "knowledge",
    "id": "rag-retrieval",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 83,
    "domain": "remote-sensing-truth",
    "id": "raster-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 1,
    "domain": "remote-sensing-truth",
    "id": "raster-tiler-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "realtime-voice-experimental",
    "id": "realtime-agent",
    "tested": true,
    "type": "worker",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 6,
    "domain": "realtime-control-plane-experimental",
    "id": "realtime-session",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 1,
    "domain": "remote-sensing-workspace",
    "id": "remote-sensing-workspace-bff",
    "tested": true,
    "type": "bff",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 515,
    "domain": "platform-core",
    "id": "sahool-platform",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 1,
    "domain": "fields-boundary",
    "id": "sam2-inference",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 11,
    "domain": "ground-ingest",
    "id": "scout-ingest-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 21,
    "domain": "soil",
    "id": "soil-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 8,
    "domain": "agents",
    "id": "supervisor-agent",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "messaging-channel",
    "id": "telegram-bot",
    "tested": null,
    "type": "service",
    "wired": null,
    "wiringDisposition": null
  },
  {
    "capabilityCount": 4,
    "domain": "media",
    "id": "tts-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 19,
    "domain": "vegetation-interpretation",
    "id": "vegetation-analysis-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 4,
    "domain": "media",
    "id": "video-processor",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 22,
    "domain": "weather-truth",
    "id": "weather-service",
    "tested": true,
    "type": "service",
    "wired": true,
    "wiringDisposition": "consumed"
  },
  {
    "capabilityCount": 0,
    "domain": "weather-truth",
    "id": "weather-signal-engine",
    "tested": false,
    "type": "worker",
    "wired": true,
    "wiringDisposition": "consumed"
  }
];
