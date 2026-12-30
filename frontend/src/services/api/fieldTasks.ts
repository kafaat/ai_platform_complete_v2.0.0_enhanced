import { kongApi } from './client';
import { unwrapList } from '../../lib/paginated';

export type FieldTaskStatus = 'pending' | 'planned' | 'in_progress' | 'completed' | 'cancelled' | string;

export interface SatelliteSource {
  asset_id: string;
  scene_id: string;
  acquisition_date: string;
  index_name: string;
  satellite: string | null;
  algorithm_version: string | null;
  geometry_revision: number | null;
}

export interface TerrainSource {
  source_key: string;
  kind: 'dem_product' | 'field_record';
  product_id?: string | null;
  dem_version?: string | null;
  geometry_hash?: string | null;
  generated_at?: string | null;
  cell_size_m?: number | null;
  algorithm_version?: string | null;
  elevation_m?: number | null;
  slope_pct?: number | null;
  aspect?: string | null;
  summaries: Record<string, Record<string, number>>;
}

export interface FieldTaskSummary {
  estimated_cost_usd?: number | null;
  actual_cost_usd?: number | null;
  terrain_sources?: TerrainSource[];
  satellite_sources?: SatelliteSource[];
  task_id?: string;
  id?: string;
  field_id?: string;
  title_ar?: string;
  title?: string;
  task_type?: string; // ما يعيده الخادم فعلاً (TaskSummary) — مصدر التسمية في مساحة العمل
  description_ar?: string;
  status?: FieldTaskStatus;
  priority?: number | string;
  recommended_date?: string | null;
  due_at?: string | null;
  notes?: string | null;
  [key: string]: unknown;
}

export interface FieldTaskListResponse {
  tasks: FieldTaskSummary[];
  degraded?: boolean;
  warning_ar?: string;
}

// An unread list cannot certify a zero count. Only accept task envelopes or a bare list.
export function readTaskPage<T>(response: unknown) {
  const body = response as Record<string, unknown> | null;
  const lists = [body?.tasks, body?.items, body?.results, body?.rows, body?.data].filter(Array.isArray);
  if (body?.degraded === true || (!Array.isArray(response) && lists.length !== 1)) {
    throw new Error('Task list unavailable');
  }
  const page = unwrapList<T>(Array.isArray(response) ? response : { ...body, items: lists[0] });
  if (page.items.some(value => {
    const row = value as FieldTaskSummary;
    return !row || typeof row !== 'object' || Array.isArray(row)
      || typeof row.field_id !== 'string' || !row.field_id.trim()
      || typeof row.status !== 'string' || !row.status.trim();
  })) throw new Error('Invalid task row');
  if (body?.truncated === true || body?.has_more === true || body?.next_offset != null) {
    return { ...page, truncated: true };
  }
  return page;
}

export const getFieldTasks = (fieldId: string): Promise<FieldTaskListResponse> =>
  kongApi.get<FieldTaskListResponse>('/api/v1/tasks', { params: { field_id: fieldId } }).then(r => {
    const page = readTaskPage<FieldTaskSummary>(r.data);
    if (page.truncated || page.items.some(row => row.field_id !== fieldId)) {
      throw new Error('Incomplete or mismatched field tasks');
    }
    return { ...r.data, tasks: page.items };
  });
