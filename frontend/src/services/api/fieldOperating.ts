// ═══════════════════════════════════════════════════════════════
// SAHOOL UI-4 — Field Operating API contracts
// Readiness / Data Completeness / Unified Timeline / Priority Queue
//
// هذه طبقة عقود أمامية فقط فوق endpoints موجودة/مخططة. لا تُلفّق بيانات؛
// عند الفشل يرمي العميل الخطأ كي تعرض الواجهة empty/error/degraded state.
// ═══════════════════════════════════════════════════════════════

import { kongApi } from './client';

export type CompletenessStatus = 'complete' | 'partial' | 'missing' | 'unknown' | 'stale';

export interface FieldReadinessItem {
  key: string;
  label_ar?: string;
  status: CompletenessStatus;
  weight?: number;
  reason_ar?: string;
  action_label_ar?: string;
  action_route?: string;
}

export interface FieldReadinessResponse {
  field_id: string;
  score: number;
  calibrated?: boolean;
  items: FieldReadinessItem[];
  missing?: string[];
  warnings?: string[];
  note_ar?: string;
}

/** One missing dimension with its guidance (core/field_completeness.py, heaviest first). */
export interface FieldCompletenessImprovement {
  dimension: string;
  label_ar: string;
  weight: number;
  why_ar: string;
  how_ar: string;
}

/** score_field_completeness() plus field_id and soil_lab from routers/field_completeness.py
 *  (pinned by tests_v9/test_ui_contract_p1_server_fixtures.py). The score is score_pct. */
export interface FieldDataCompletenessResponse {
  field_id: string;
  score_pct?: number;
  level?: string;
  present?: string[];
  missing?: string[];
  improvements_ar?: FieldCompletenessImprovement[];
  note_ar?: string;
  soil_lab?: Record<string, unknown>;
  [key: string]: unknown;
}

export type { FieldTimelineEvent, FieldUnifiedTimelineParams, FieldUnifiedTimelineResponse } from './fieldTimeline';


export const getFieldUnifiedTimeline = (
  fieldId: string,
  params?: import('./fieldTimeline').FieldUnifiedTimelineParams,
): Promise<import('./fieldTimeline').FieldUnifiedTimelineResponse> =>
  // UI-32: compatibility wrapper; domain module and this stable route stay explicit.
  kongApi.get<import('./fieldTimeline').FieldUnifiedTimelineResponse>(`/api/v1/fields/${fieldId}/unified-timeline`, { params }).then(r => r.data);

export interface PriorityQueueItem {
  id: string;
  type: 'alert' | 'recommendation' | 'task' | 'weather_window' | 'imagery' | 'scouting' | 'sensor' | 'equipment' | string;
  title_ar: string;
  field_id?: string;
  season_id?: string;
  severity?: 'low' | 'medium' | 'high' | 'critical' | string;
  due_at?: string;
  confidence?: number;
  yield_impact?: number;
  action?: Record<string, unknown>;
  reasons?: string[];
}

export interface PriorityQueueResponse {
  scope: 'farm' | 'field';
  farm_id?: string;
  field_id?: string;
  items: PriorityQueueItem[];
  snapshot?: string;
  next_offset?: number | null;
  degraded?: boolean;
  warning_ar?: string;
}

export const getFieldReadiness = (fieldId: string): Promise<FieldReadinessResponse> =>
  kongApi.get<FieldReadinessResponse>(`/api/v1/fields/${fieldId}/readiness`).then(r => r.data);

export const getFieldDataCompleteness = (fieldId: string): Promise<FieldDataCompletenessResponse> =>
  kongApi.get<FieldDataCompletenessResponse>(`/api/v1/fields/${fieldId}/data-completeness`).then(r => r.data);

export const getFarmPriorityQueue = (farmId: string): Promise<PriorityQueueResponse> =>
  kongApi.get<PriorityQueueResponse>(`/api/v1/farms/${farmId}/priority-queue`).then(r => r.data);

export const getFieldPriorityQueue = (
  fieldId: string, options?: { signal: AbortSignal; expectedAuthScope: string; params?: { offset: number } },
): Promise<PriorityQueueResponse> =>
  kongApi.get<PriorityQueueResponse>(`/api/v1/fields/${encodeURIComponent(fieldId)}/priority-queue`, options).then(r => r.data);

export interface FieldIntegrations {
  field_id: string;
  tenant_id: string;
  farm_id: string;
  season_id: string | null;
  device_id: string | null;
  links: Partial<Record<'field_services' | 'graph' | 'gis_catalog' | 'gis_analysis' | 'gis_export' | 'gis_edit' | 'gis_cog', boolean>> & Record<'salinity' | 'observations' | 'stress' | 'economics' | 'manual' | 'leases', boolean>;
  memory: { status: string; as_of: string; burden: number | null; observations: number; sources: string[] } | null;
}

export async function getFieldIntegrations(
  field: string, season: string | null | undefined, device: string | null | undefined,
  options: { signal: AbortSignal; expectedAuthScope: string; tenant: string },
): Promise<FieldIntegrations> {
  const { signal, expectedAuthScope, tenant } = options;
  const { data } = await kongApi.get<FieldIntegrations>(`/api/v1/fields/${encodeURIComponent(field)}`, {
    params: { view: 'integrations', season_id: season || undefined, device_id: device || undefined },
    signal, expectedAuthScope,
  });
  const flags = ['salinity', 'stress', 'observations', 'economics', 'manual', 'leases'] as const;
  if (signal.aborted || !data?.farm_id || data.tenant_id !== tenant ||
      data.field_id !== field || data.season_id !== (season || null) ||
      data.device_id !== (device || null) ||
      flags.some(flag => typeof data.links?.[flag] !== 'boolean')) {
    throw new Error('unexpected integration scope');
  }
  return data;
}
