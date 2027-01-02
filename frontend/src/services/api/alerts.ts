import { kongApi } from './client';

// ══════════════════════════════════════════════════════════════════
// ALERTS — التنبيهات الزراعيّة المُصنَّفة لكلّ مستأجِر (sahool-platform v36).
// ربط حيّ بلا fallback وهميّ: عند الخطأ (503 DB / 403 RBAC) يُرمى ليعرض الـUI
// حالة صادقة. field:view للقراءة، field:edit للإنشاء/الإقرار.
// ══════════════════════════════════════════════════════════════════
export type AlertType =
  | 'low_moisture' | 'heavy_rain' | 'disease_risk'
  | 'heat_stress' | 'frost_risk' | 'vegetation_stress' | 'drought_risk' | 'flood_risk' | 'other';

export type AlertSeverity = 'info' | 'watch' | 'warning' | 'critical';
export type AlertStatus = 'active' | 'acknowledged' | 'resolved';

export interface AlertRecord {
  alert_id:    string;
  field_id:    string | null;
  alert_type:  AlertType | string;
  severity:    AlertSeverity | string;
  title_ar:    string | null;
  message_ar:  string | null;
  status:      AlertStatus | string;
  created_at:  string | null;
}

export interface AlertCreateInput {
  alert_type: AlertType;
  severity:   AlertSeverity;
  title_ar?:  string;
  message_ar?: string;
  field_id?:  string;
}

export interface AlertListFilters {
  status?:   AlertStatus;
  severity?: AlertSeverity;
}

export const fetchAlerts = (filters: AlertListFilters = {}): Promise<AlertRecord[]> =>
  kongApi.get<AlertRecord[]>('/api/v1/alerts', { params: filters }).then(r => (Array.isArray(r.data) ? r.data : []));

export const createAlert = (payload: AlertCreateInput): Promise<AlertRecord> =>
  kongApi.post<AlertRecord>('/api/v1/alerts', payload).then(r => r.data);

export const acknowledgeAlert = (alertId: string): Promise<AlertRecord> =>
  kongApi.patch<AlertRecord>(`/api/v1/alerts/${alertId}/acknowledge`).then(r => r.data);

// تقييم تلقائيّ لتنبيهات حقل: يُولّد تنبيهات مُصنَّفة من ظروف الحقل الحاليّة
// (الطقس الحيّ) ويُدرِجها في جدول alerts (v36) مع حذف تكرار النوع النشط.
export interface AlertEvaluateResult {
  created:           AlertRecord[];
  skipped_existing:  number;
  /** أنواعٌ لم تُفحَص لغياب بياناتها. غائبة من منصّة أقدم. */
  not_evaluated?:    string[];
  assessment?: {
    freshness?: {
      weather?: { age_seconds?: number | null; is_stale?: boolean };
      soil?: { age_seconds?: number | null; used?: boolean };
      ndvi?: { age_days?: number | null; is_stale?: boolean };
    };
  };
}

export const evaluateFieldAlerts = (fieldId: string): Promise<AlertEvaluateResult> =>
  kongApi.post<AlertEvaluateResult>(`/api/v1/fields/${fieldId}/alerts/evaluate`).then(r => r.data);

// تشغيل تقييم التنبيهات لكلّ حقول المستأجِر دفعةً واحدة (أتمتة عند الطلب). معزول
// لكلّ حقل: الحقل المتعثّر يظهر بـerror دون إسقاط البقيّة (تدهور رشيق، لا 500).
export interface AlertsRunFieldSummary {
  field_id:  string;
  created:    number;
  skipped:    number;
  not_evaluated?: string[];
  error?:     string;
}
export interface AlertsRunResult {
  fields_total:      number;
  fields_evaluated:  number;
  fields_failed:     number;
  created_total:     number;
  skipped_total:     number;
  fields_not_fully_evaluated?: number;
  per_field:         AlertsRunFieldSummary[];
}

export const runAllFieldsAlerts = (): Promise<AlertsRunResult> =>
  kongApi.post<AlertsRunResult>('/api/v1/automation/alerts/run').then(r => r.data);
