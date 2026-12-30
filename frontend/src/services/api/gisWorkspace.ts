import { kongApi } from './client';
import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';
import type { StacCollection, StacItem } from '../../lib/gisCatalog';

export type GisRequest = { login: InspectionScope; field: string; signal: AbortSignal };
export type Scene = {
  scene_id: string;
  score: number;
  accepted: boolean;
  record: { id: string; field_id: string; tenant_id: string; index_type: string; product_date: string };
};
export type Draft = { field_id: string; undo_stack: { note?: string }[]; redo_stack: { note?: string }[] };
type FieldFeature = {
  id: string;
  geometry: { type: string; coordinates: unknown } | null;
  properties: { name: string; crop: string | null; area_ha: number | null };
};

function config(r: GisRequest, params: Record<string, string | boolean> = {}) {
  return {
    expectedAuthScope: r.login.authScope,
    signal: r.signal,
    params: { ...params, workspace_field: r.field },
  };
}

async function checked<T>(r: GisRequest, send: () => Promise<{ data: T }>) {
  function current() {
    assertInspectionSession(r.login);
    if (!r.field.trim() || r.signal.aborted) throw new Error('GIS scope expired');
  }
  current();
  const { data } = await send();
  current();
  if (data == null) throw new Error('Missing response');
  return data;
}

function scoped(r: GisRequest, index: string) {
  return config(r, { field_id: r.field, index_type: index });
}

export function stacStandards(r: GisRequest) {
  return checked(r, () =>
    kongApi.get<{ conformsTo: string[] }>('/api/v1/gis/cloud-native/stac/conformance', config(r)),
  );
}
export function stacFilters(r: GisRequest) {
  return checked(r, () =>
    kongApi.get<{ properties: Record<string, unknown> }>('/api/v1/gis/cloud-native/stac/queryables', config(r)),
  );
}
export function indexCollection(r: GisRequest, index: string) {
  return checked(r, () =>
    kongApi.get<StacCollection>(
      `/api/v1/gis/cloud-native/stac/collections/${encodeURIComponent('sahool-' + index)}`,
      config(r),
    ),
  );
}
export function ogcLanding(r: GisRequest) {
  return checked(r, () =>
    kongApi.get<{ title: string; links: { rel: string }[] }>('/api/v1/gis/cloud-native/ogc', config(r)),
  );
}
export async function ogcField(r: GisRequest) {
  const data = await checked(r, () =>
    kongApi.get<{ features: FieldFeature[] }>(
      '/api/v1/gis/cloud-native/ogc/collections/fields/items',
      config(r, { field_id: r.field }),
    ),
  );
  if (data.features.length !== 1 || data.features[0].id !== r.field) throw new Error('Unexpected field');
  return data.features[0];
}
export async function rankedScenes(r: GisRequest, index: string) {
  const { ranked } = await checked(r, () =>
    kongApi.get<{ ranked: Scene[] }>('/api/v1/gis/cloud-native/scene-ranking', scoped(r, index)),
  );
  if (
    ranked.some(
      ({ record }) =>
        record.tenant_id !== r.login.scope ||
        record.field_id !== r.field ||
        record.index_type !== index ||
        !record.id,
    )
  )
    throw new Error('Unexpected scene');
  return ranked;
}
export function processingPlan(r: GisRequest, index: string) {
  return checked(r, () =>
    kongApi.get<{ selected_scene_ids: string[]; pipeline: string[] }>(
      '/api/v1/gis/cloud-native/scene-processing-plan',
      scoped(r, index),
    ),
  );
}
export function fieldMosaic(r: GisRequest, index: string) {
  return checked(r, () =>
    kongApi.get<{ tiles: Record<string, string[]>; minzoom: number; maxzoom: number }>(
      '/api/v1/gis/cloud-native/mosaicjson',
      scoped(r, index),
    ),
  );
}
export function tileInfo(r: GisRequest, raster: string) {
  return checked(r, () =>
    kongApi.get<{ bounds: number[] | null; minzoom: number; maxzoom: number }>(
      `/api/v1/gis/cloud-native/rasters/${encodeURIComponent(raster)}/tilejson.json`,
      config(r),
    ),
  );
}
export async function tileImage(r: GisRequest, raster: string, z: number, x: number, y: number) {
  const png = await checked(r, () =>
    kongApi.get<Blob>(
      `/api/v1/gis/cloud-native/rasters/${encodeURIComponent(raster)}/tiles/${z}/${x}/${y}.png`,
      { ...config(r), responseType: 'blob' },
    ),
  );
  if (!png.size || png.type !== 'image/png') throw new Error('Expected PNG');
  return png;
}
export async function exportGeometry(r: GisRequest) {
  const file = await checked(r, () =>
    kongApi.post<Blob>('/api/v1/gis/cloud-native/geoparquet/export', null, {
      ...config(r, { field_id: r.field, download: true }),
      responseType: 'blob',
    }),
  );
  const type = file.type.split(';')[0];
  if (!file.size || !['application/x-ndjson', 'application/vnd.apache.parquet'].includes(type))
    throw new Error('Expected field export');
  return { file, extension: type === 'application/x-ndjson' ? 'jsonl' : 'geoparquet' };
}

export type CogAsset = {
  index_type: string;
  product_date: string;
  scene_id: string | null;
  cog_url: string;
  resolution_m: number | null;
  cloud_pct: number | null;
};
export async function registerImage(r: GisRequest, asset: CogAsset) {
  const ack = await checked(r, () =>
    kongApi.post<{ registered: boolean; stac_item: StacItem; quality: { score: number } }>(
      '/api/v1/gis/cloud-native/cog-registry',
      { ...asset, field_id: r.field },
      config(r),
    ),
  );
  const props = ack.stac_item.properties;
  if (!ack.registered || props['sahool:tenant_id'] !== r.login.scope || props['sahool:field_id'] !== r.field)
    throw new Error('Unexpected raster receipt');
  return { scene: ack.stac_item.id, score: ack.quality.score };
}
export async function lockField(r: GisRequest, minutes: number) {
  const lock = await checked(r, () =>
    kongApi.post<{ field_id: string; locked: boolean; expires_at: string }>(
      '/api/v1/gis/cloud-native/locks',
      { field_id: r.field, ttl_seconds: minutes * 60 },
      config(r),
    ),
  );
  if (!lock.locked || lock.field_id !== r.field || !Number.isFinite(Date.parse(lock.expires_at)))
    throw new Error('Unexpected lock');
  return lock.expires_at;
}
export function releaseField(r: GisRequest) {
  return checked(r, () =>
    kongApi.delete<{ released: boolean }>(
      `/api/v1/gis/cloud-native/locks/${encodeURIComponent(r.field)}`,
      config(r),
    ),
  );
}
export function saveDraft(r: GisRequest, layer: string, zoom: number) {
  return checked(r, () =>
    kongApi.post<Draft>(
      '/api/v1/gis/cloud-native/editing-sessions',
      { field_id: r.field, viewport: { zoom }, enabled_layers: [layer], active_tool: 'annotation' },
      config(r),
    ),
  );
}
export function editHistory(r: GisRequest, action: 'push' | 'undo' | 'redo', note?: string) {
  return checked(r, () =>
    kongApi.post<Draft>(
      '/api/v1/gis/cloud-native/editing-sessions/undo-redo',
      { field_id: r.field, action, event: action === 'push' ? { note } : undefined },
      config(r),
    ),
  );
}

export function boundaryPlan(r: GisRequest) {
  return checked(r, () =>
    kongApi.post<{ model: string; steps: string[] }>(
      '/api/v1/gis/cloud-native/ai-boundary/plan',
      { field_id: r.field },
      config(r),
    ),
  );
}
export function boundaryPreview(r: GisRequest, geometry: object) {
  return checked(r, () =>
    kongApi.post<{ area_ha: number | null; method: string; topology: { valid: boolean } }>(
      '/api/v1/gis/cloud-native/phase6/boundaries/extract',
      { field_id: r.field, seed_geometry: geometry, human_review_required: true },
      config(r),
    ),
  );
}
export function summarizeZones(r: GisRequest, values: number[], n_zones: number) {
  return checked(r, () =>
    kongApi.post<{ zones: { zone: string; count: number; pct: number }[] }>(
      '/api/v1/gis/cloud-native/management-zones/summary',
      { values, n_zones },
      config(r),
    ),
  );
}
export function prescription(r: GisRequest, crop: string, prescription_type: string, factors: number[]) {
  const zone_features = factors.map((rate_multiplier, i) => ({ zone: i + 1, rate_multiplier }));
  return checked(r, () =>
    kongApi.post<{ features: { properties: { zone: number; rate: number; unit: string } }[] }>(
      '/api/v1/gis/cloud-native/phase6/prescriptions/generate',
      { zone_features, crop, prescription_type },
      config(r),
    ),
  );
}
export function yieldStability(r: GisRequest, history: Record<string, number[]>) {
  return checked(r, () =>
    kongApi.post<{ classes: { zone: string; label: string; mean_yield: number; years: number }[] }>(
      '/api/v1/gis/cloud-native/phase6/yield-stability',
      { history },
      config(r),
    ),
  );
}
export function profitability(r: GisRequest, yields: number[], price: number, cost: number) {
  const zones = yields.map((expected_yield_t_ha, i) => ({ zone: i + 1, expected_yield_t_ha }));
  return checked(r, () =>
    kongApi.post<{ features: { zone: number; profit_per_ha: number | null }[] }>(
      '/api/v1/gis/cloud-native/phase6/profitability-map',
      { zones, market_price_per_t: price, variable_costs_per_ha: { total: cost } },
      config(r),
    ),
  );
}
export function twinPreview(r: GisRequest, farm: string, crop: string, area: number | null) {
  return checked(r, () =>
    kongApi.post<{
      snapshot_id: string;
      preview_only: boolean;
      decision_eligible: boolean;
      field_count: number;
    }>(
      '/api/v1/gis/cloud-native/phase6/digital-twin/snapshot',
      { farm: { farm_id: farm }, fields: [{ field_id: r.field, crop, area_ha: area }] },
      config(r),
    ),
  );
}
