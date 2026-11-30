import { kongApi } from './client';

/**
 * Capability-registry owner of this client (static link read by
 * scripts/ci/capability_mapping_engine.py from functional text). Most of its calls are
 * STAC root/search with quality filters and the scene ranking / processing plan under
 * `/api/v1/gis/cloud-native/`; the other endpoints it calls are secondary. Keep this
 * comment free of other capability IDs and registry terms: the scanner reads .ts files
 * raw, comments included.
 */
export const GIS_CLOUD_NATIVE_CAPABILITY_ID = 'SAT-001' as const;

export interface StacSearchParams {
  field_id?: string;
  index_type?: string;
  min_quality?: number;
  max_cloud?: number;
  bbox?: number[];
  limit?: number;
}

export interface SceneProcessingPlan {
  pipeline: string[];
  selected_scene_ids: string[];
  ranked: Array<{ scene_id: string; rank: number; score: number; accepted: boolean; reason: string }>;
  mosaic_ready: boolean;
}

export interface TileCachePlan {
  strategy: string;
  entries: Array<{
    raster_id: string;
    index_type: string;
    cache_key: string;
    minzoom: number;
    maxzoom: number;
    ttl_seconds: number;
  }>;
  purge_on: string[];
}

export interface BoundaryExtractionPlan {
  field_id: string;
  model: string;
  input_type: string;
  bbox?: number[] | null;
  steps: string[];
  status: string;
  requires_human_review: boolean;
}

export interface ManagementZoneSummary {
  n_zones?: number;
  zones: Array<{ zone: string; count: number; pct: number }>;
  error?: string;
  count?: number;
}

export interface EditingUndoRedoResult {
  field_id: string;
  undo_stack: unknown[];
  redo_stack: unknown[];
  can_undo: boolean;
  can_redo: boolean;
}

export const fetchStacRoot = (): Promise<Record<string, unknown>> =>
  kongApi.get<Record<string, unknown>>('/api/v1/gis/cloud-native/stac').then(r => r.data);

export const searchStacItems = (params: StacSearchParams = {}): Promise<Record<string, unknown>> =>
  kongApi.post<Record<string, unknown>>('/api/v1/gis/cloud-native/stac/search', params).then(r => r.data);

export const fetchSceneProcessingPlan = (fieldId?: string, indexType?: string): Promise<SceneProcessingPlan> =>
  kongApi
    .get<SceneProcessingPlan>('/api/v1/gis/cloud-native/scene-processing-plan', {
      params: { field_id: fieldId, index_type: indexType },
    })
    .then(r => r.data);

export const fetchTileCachePlan = (fieldId?: string, indexType?: string): Promise<TileCachePlan> =>
  kongApi
    .get<TileCachePlan>('/api/v1/gis/cloud-native/tile-cache-plan', {
      params: { field_id: fieldId, index_type: indexType },
    })
    .then(r => r.data);

export const fetchOgcCollections = (): Promise<Record<string, unknown>> =>
  kongApi.get<Record<string, unknown>>('/api/v1/gis/cloud-native/ogc/collections').then(r => r.data);

export const planAiBoundaryExtraction = (
  fieldId: string,
  inputType = 'sentinel2',
  bbox?: number[],
  model = 'sam2-geosam',
): Promise<BoundaryExtractionPlan> =>
  kongApi
    .post<BoundaryExtractionPlan>('/api/v1/gis/cloud-native/ai-boundary/plan', {
      field_id: fieldId,
      input_type: inputType,
      bbox,
      model,
    })
    .then(r => r.data);

export const summarizeManagementZones = (values: number[], nZones = 3): Promise<ManagementZoneSummary> =>
  kongApi
    .post<ManagementZoneSummary>('/api/v1/gis/cloud-native/management-zones/summary', {
      values,
      n_zones: nZones,
    })
    .then(r => r.data);

export const updateEditingUndoRedo = (
  fieldId: string,
  action: 'push' | 'undo' | 'redo',
  event?: Record<string, unknown>,
): Promise<EditingUndoRedoResult> =>
  kongApi
    .post<EditingUndoRedoResult>('/api/v1/gis/cloud-native/editing-sessions/undo-redo', {
      field_id: fieldId,
      action,
      event,
    })
    .then(r => r.data);
