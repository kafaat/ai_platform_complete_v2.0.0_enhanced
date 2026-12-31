// قواعد الصمامات وتوقيت المزرعة (ADR-0068). الخادم يحسب الجدول على التوقيتين ويملك الحدود والسجلّ.
import { kongApi } from './client';

/** ساعات وأيّام على توقيت واحد. بلا ساعات: اليوم كلّه؛ days بلا قيمة: كلّ الأيّام؛ 0 = الإثنين. */
export interface RuleHours { start: string | null; end: string | null; days: number[] | null }
/** null: توقيتٌ لا يُعرف (المزرعة بلا منطقة زمنيّة صالحة). */
export interface RuleSchedule { farm: RuleHours | null; utc: RuleHours | null }
export type Conversion = 'same_time' | 'same_hours';

export interface ValveRule {
  rule_id: string;
  name: string | null;
  enabled: boolean;
  /** قاعدة إغلاق: لا يقيّدها شيء ولا تُعدَّل من الإعدادات. */
  closes: boolean;
  field_name: string | null;
  device: string;
  sensor: string;
  operator: string;
  threshold: number | null;
  time_basis: 'utc' | 'farm_local';
  schedule: RuleSchedule;
  max_daily_runs: number;
  cooldown_sec: number;
  version: string;
  notes: { code: string; message_ar: string }[];
  /** لقاعدة فتح قديمة على UTC فقط: ما تصير إليه بكلّ معنى لساعاتها. */
  conversions: Record<Conversion, RuleSchedule> | null;
}

export interface ValveChange {
  /** null: تغيّر توقيت المزرعة. */
  rule_id: string | null;
  previous: Record<string, unknown> | null;
  new: Record<string, unknown> | null;
  changed_by: string | null;
  changed_at: string;
}

export interface ValveRules {
  farm_id: string;
  can_manage: boolean;
  timezone: string | null;
  timezone_valid: boolean;
  utc_offset_minutes: number | null;
  clocks_move: boolean | null;
  rules: ValveRule[];
  /** بصمة قواعد الفتح التي تتحرّك مع توقيت المزرعة، كما قُرئت: تُرسَل مع توقيتها الجديد. */
  rules_version: string;
  /** قواعد لا تقع على مزرعة؛ null حين لا يحقّ لصاحب الطلب أن يعرف. */
  rules_without_farm: number | null;
  history: ValveChange[];
}

export interface RuleEdit {
  time_window_start?: string | null;
  time_window_end?: string | null;
  days_of_week?: number[] | null;
  max_daily_runs?: number;
  cooldown_sec?: number;
  convert?: Conversion;
}

const part = encodeURIComponent;

export const getValveRules = (farmId: string): Promise<ValveRules> =>
  kongApi.get<ValveRules>(`/api/v1/farms/${part(farmId)}/valve-rules`).then((r) => r.data);

/** ما رآه الشخص حين فتح نموذج التوقيت. */
export interface ZoneSeen { zone: string | null; rules: string }

export const setFarmTimezone = (farmId: string, timezone: string, seen: ZoneSeen) =>
  kongApi.put(`/api/v1/farms/${part(farmId)}/timezone`, { timezone, expected_timezone: seen.zone, expected_rules: seen.rules })
    .then((r) => r.data);

export const updateValveRule = (farmId: string, ruleId: string, version: string, edit: RuleEdit) =>
  kongApi.patch(`/api/v1/farms/${part(farmId)}/valve-rules/${part(ruleId)}`, { expected_version: version, ...edit })
    .then((r) => r.data);
