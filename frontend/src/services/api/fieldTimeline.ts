// SAHOOL UI-32 — Field Workspace timeline API domain module
// Backend-owned unified timeline. The frontend never fabricates timeline events.

import { kongApi } from './client';

// The shape is TimelineEvent.to_dict / FieldTimeline.to_dict in
// services/sahool-platform/api/field_timeline.py, plus season_id and degraded from
// routers/field_workspace_timeline.py (pinned by tests_v9/test_ui_contract_p1_server_fixtures.py).
// The server sends no event_id, occurred_at, title_ar or description_ar.
export interface FieldTimelineEvent {
  timestamp?: string;
  event_type?: string;
  category?: string;
  summary_ar?: string;
  actor_id?: string | number | null;
  payload?: Record<string, unknown>;
}

export interface FieldUnifiedTimelineResponse {
  field_id: string;
  season_id?: string | null;
  events: FieldTimelineEvent[];
  total_events?: number;
  earliest_at?: string | null;
  latest_at?: string | null;
  category_counts?: Record<string, number>;
  /** true when the database is off or the read failed: the empty list is not "no events". */
  degraded?: boolean;
  note_ar?: string;
  error?: string;
  [key: string]: unknown;
}

export interface FieldUnifiedTimelineParams {
  limit?: number;
  newest_first?: boolean;
  category?: string;
  season_id?: string | null;
}

export const getFieldUnifiedTimeline = (
  fieldId: string,
  params?: FieldUnifiedTimelineParams,
): Promise<FieldUnifiedTimelineResponse> =>
  kongApi.get<FieldUnifiedTimelineResponse>(`/api/v1/fields/${fieldId}/unified-timeline`, { params }).then(r => r.data);
