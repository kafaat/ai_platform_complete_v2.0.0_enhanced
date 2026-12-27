import type { AxiosRequestConfig } from 'axios';
import { kongApi } from './client';

/**
 * Capability-registry owner of this client (static link read by
 * scripts/ci/capability_mapping_engine.py from functional text). Its calls hit
 * `/api/v1/fields/{id}/productivity-zones` and `/zone-sampling-plan`, served by
 * services/sahool-platform/api/routers/productivity.py, which maps to the same
 * capability. Keep this comment free of other capability IDs and registry terms: the
 * scanner reads .ts files raw, comments included.
 */
export const PRODUCTIVITY_ZONES_CAPABILITY_ID = 'PA-001' as const;

export type ProductivityZoneClass = 'low' | 'medium' | 'high' | 'problem';
export type ActionPriority = 'critical' | 'high' | 'medium' | 'low';

export interface ProductivityObservationInput {
  id: string;
  area_ha: number;
  ndvi_mean?: number | null;
  ndvi_cv?: number | null;
  yield_rel?: number | null;
  soil_ec_dsm?: number | null;
  soil_ec_method?: string | null;
  soil_ph?: number | null;
  lat?: number | null;
  lng?: number | null;
}

export interface ProductivityZoneResult {
  field_id: string;
  tenant_id?: string;
  zones: Array<{
    zone_id: string;
    zone_class: ProductivityZoneClass;
    area_ha: number;
    observation_ids: string[];
    score: number;
    confidence: number;
    limiting_factors_ar: string[];
    sampling_priority: ActionPriority;
  }>;
  summary: Record<
    string,
    { area_ha: number; count: number; area_pct: number; mean_score: number; limiting_factors_ar: string[] }
  >;
  total_area_ha: number;
  mean_confidence: number;
  data_sufficiency: 'sufficient' | 'limited' | string;
  source_policy?: string;
}

export interface ZoneSamplingPlanResult {
  field_id: string;
  tenant_id?: string;
  sample_points: Array<{
    sample_id: string;
    zone_id: string;
    zone_class: ProductivityZoneClass;
    latitude: number;
    longitude: number;
    depth_cm_from: number;
    depth_cm_to: number;
    priority: ActionPriority;
    reason_ar: string;
  }>;
  unplaceable_observation_ids: string[];
  count: number;
  source_policy?: string;
}

export interface DailyAiBriefResult {
  field_id?: string | null;
  tenant_id?: string;
  headline_ar: string;
  actions: Array<{
    action_id: string;
    priority: ActionPriority;
    title_ar: string;
    reason_ar: string;
    field_id?: string | null;
    zone_id?: string | null;
    source: string;
  }>;
  source_count: number;
  is_grounded: boolean;
  input_source?: 'caller_supplied_signals_and_tasks';
  source_policy?: string;
}

type PrecisionRequestConfig = Pick<AxiosRequestConfig, 'signal' | 'expectedAuthScope'>;

export const buildProductivityZones = (
  fieldId: string,
  observations: ProductivityObservationInput[],
  config?: PrecisionRequestConfig,
): Promise<ProductivityZoneResult> =>
  kongApi
    .post<ProductivityZoneResult>(
      `/api/v1/fields/${encodeURIComponent(fieldId)}/productivity-zones`,
      { field_id: fieldId, observations },
      config,
    )
    .then(r => r.data);

export const buildZoneSamplingPlan = (
  fieldId: string,
  observations: ProductivityObservationInput[],
  config?: PrecisionRequestConfig,
): Promise<ZoneSamplingPlanResult> =>
  kongApi
    .post<ZoneSamplingPlanResult>(
      `/api/v1/fields/${encodeURIComponent(fieldId)}/zone-sampling-plan`,
      { field_id: fieldId, observations },
      config,
    )
    .then(r => r.data);

export const fetchDailyAiBrief = (
  fieldId: string,
  signals: Record<string, unknown> = {},
  tasks: Record<string, unknown>[] = [],
  config?: PrecisionRequestConfig,
): Promise<DailyAiBriefResult> =>
  kongApi
    .post<DailyAiBriefResult>(
      `/api/v1/fields/${encodeURIComponent(fieldId)}/daily-ai-brief`,
      { field_id: fieldId, signals, tasks },
      config,
    )
    .then(r => r.data);
