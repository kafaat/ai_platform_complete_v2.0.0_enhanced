// ══════════════════════════════════════════════════════
// SAHOOL — services/api/reports.ts
// تقارير وتحليلات (حيّة، tenant-scoped + RBAC). مُستخرجة من api.ts (تفكيك تدريجيّ؛ سلوك محفوظ).
// ══════════════════════════════════════════════════════
import { kongApi } from './client';

// ══════════════════════════════════════════════════════════════════
// REPORTS — تقارير وتحليلات (حيّة، tenant-scoped + RBAC field:view)
// تجميع من جداول قائمة (مزارع/حقول/مواسم/عمليّات/تنبيهات) عبر COUNT/SUM/GROUP BY.
// لا fallback وهميّ — الخطأ (503 DB / 404 / 403) يُرفع لتعرض الواجهة حالة صادقة.
// ══════════════════════════════════════════════════════════════════
export interface AreaByCrop {
  crop:    string;
  area_ha: number;
}
export interface FarmSummary {
  farms_count:          number;
  fields_count:         number;
  total_area_ha:        number;
  active_seasons_count: number;
  activities_total:     number;
  activities_by_status: Record<string, number>;
  open_alerts_count:    number;
  area_by_crop:         AreaByCrop[];
}
export const getFarmSummary = (): Promise<FarmSummary> =>
  kongApi.get<FarmSummary>('/api/v1/reports/farm-summary').then(r => r.data);

export interface ReportAlert {
  alert_id:   string;
  field_id:   string | null;
  alert_type: string;
  severity:   string;
  title_ar:   string | null;
  message_ar: string | null;
  status:     string;
  created_at: string | null;
}
export interface FieldReportSeason {
  season_id:   string;
  crops:       string[];
  cultivar:    string | null;
  sowing_date: string | null;
  season_end:  string | null;
  status:      string;
}
export interface FieldReportSummary {
  field_id:             string;
  name:                 string;
  area_ha:              number;
  crop:                 string | null;
  soil_type:            string | null;
  current_season:       FieldReportSeason | null;
  activities_total:     number;
  activities_by_type:   Record<string, number>;
  activities_by_status: Record<string, number>;
  recent_alerts:        ReportAlert[];
}
export const getFieldReportSummary = (fieldId: string): Promise<FieldReportSummary> =>
  kongApi.get<FieldReportSummary>(`/api/v1/reports/field/${fieldId}/summary`).then(r => r.data);

export interface SeasonReportSummary {
  season_id:        string;
  field_id:         string;
  crops:            string[];
  cultivar:         string | null;
  irrigation_type:  string | null;
  sowing_date:      string | null;
  season_end:       string | null;
  status:           string;
  stage_count:      number;
  activities_count: number;
}
export const getSeasonReportSummary = (seasonId: string): Promise<SeasonReportSummary> =>
  kongApi.get<SeasonReportSummary>(`/api/v1/reports/season/${seasonId}/summary`).then(r => r.data);

// ── محاكاة الموسم (Crop-model simulation, RUE/FAO-56) — v39 ──────────
// تقديرات نموذجيّة (إنتاج/GDD/LAI/ماء) بنطاق وثقة صريحة — لا أرقام قاطعة.
export interface SeasonSimResult {
  season_id:           string;
  crop:                string;
  crop_recognized:     boolean;
  days_simulated:      number;
  gdd_total:           number | null;
  gdd_to_maturity:     number;
  maturity_reached:    boolean | null;
  lai_max:             number | null;
  biomass_kg_ha:       number | null;
  yield_kg_ha:         number | null;
  yield_low_kg_ha:     number | null;
  yield_high_kg_ha:    number | null;
  yield_status:        string;
  limitations:         string[];
  water_need_mm:       number | null;
  water_supply_mm:     number | null;
  water_stress_factor: number | null;
  // Declared what-if when the operational yield is withheld (irrigated season, irrigation
  // unknown): "adequate_irrigation_assumed". Never the season's estimated yield.
  scenario_yield_kg_ha?: number | null;
  scenario_basis?:       string | null;
  confidence:          number;
  rationale_ar:        string;
  assumptions_ar:      string[];
  warnings_ar:         string[];
  sim_ran_at:          string;
  // إشارات صدق العرض ونافذة التشغيل كما يعيدها الخادم (SeasonSimResponse). اختياريّة:
  // لا تُفترَض قيمتها في الواجهة إن غابت.
  estimate_disclaimer_ar?: string;
  simulation_engine?:      string;
  truncated?:              boolean;
  window_days_requested?:  number | null;
  window_days_simulated?:  number | null;
  manual_irrigation_used?: boolean;
}
// يشغّل محاكاة محصوليّة للموسم ويحفظ ناتجها على الخادم (FIELD_EDIT). 503 عند تعذّر
// الطقس/القاعدة، 404 إن غاب الموسم عن المستأجِر.
// The run awaits, one after another (services/sahool-platform/api/routers/seasons.py):
// the NDVI series (raster, 20 s), the weather archive (20 s), ET0 when the archive has none
// (20 s), GDD (20 s), then saves and mirrors the context to the decision service (3 s):
// 83 s of upstream bounds plus the database reads. The client's default 15 s gave up on runs
// the server still completed and saved (Devin review on #1582). 110 s covers the chain, and
// every proxy in front of the platform allows the simulate route longer (120 s), so this
// client's own message is the one the user sees
// (tests_v9/test_season_simulation_timeout_chain.py).
export const SEASON_SIMULATION_TIMEOUT_MS = 110_000;
export const simulateSeason = (seasonId: string): Promise<SeasonSimResult> =>
  kongApi
    .post<SeasonSimResult>(`/api/v1/seasons/${seasonId}/simulate`, undefined, {
      timeout: SEASON_SIMULATION_TIMEOUT_MS,
    })
    .then(r => r.data);

// ── مواسم الحقل (مع نتائج المحاكاة المُخزَّنة sim_*) — حيّة عبر البوّابة ──
// GET /api/v1/fields/{field_id}/seasons (SeasonSummary[]، الأحدث أولاً، tenant-scoped
// + FIELD_VIEW). حقول sim_* تكون مملوءة فقط بعد تشغيل /simulate (تقديريّة)، وإلّا null
// ⇒ تعرضها الواجهة كحالة "—" صادقة لا أرقاماً مُلفَّقة. لا fallback وهميّ.
export interface SeasonSummary {
  tenant_id?: string | null;
  season_id:        string;
  field_id:         string;
  crops:            string[];
  cultivar:         string | null;
  irrigation_type:  string | null;
  seed_rate_kg_ha:  number | null;
  land_leveling_date: string | null;
  plowing_date:     string | null;
  sowing_date:      string | null;
  season_end:       string | null;
  stages:           Record<string, unknown>[];
  status:           string; // active | closed | ...
  created_at:       string | null;
  // مؤشّرات الموسم الزراعيّة (v42) — تُدخَل عند الإنشاء/التحديث، وإلّا null
  target_yield_kg_ha:  number | null; // الغلّة المستهدفة كجم/هـ
  plant_density:       number | null; // كثافة النبات (نبتة/م²)
  row_spacing_cm:      number | null; // المسافة بين الخطوط (سم)
  seed_variety_source: string | null; // مصدر/صنف البذور
  // حقول أغرونوميّة (v52) — اختياريّة، وإلّا null
  maturity:            string | null; // فترة النضج (early/medium/late)
  tillage_type:        string | null; // نوع الحراثة
  actual_yield_kg_ha:  number | null; // الغلّة الفعليّة بعد الحصاد كجم/هـ
  notes_ar:            string | null; // ملاحظات
  // نتائج المحاكاة (تُملأ عند تشغيل /simulate، وإلّا null — تقديريّة بنطاق وثقة)
  sim_yield_kg_ha:   number | null;
  sim_biomass_kg_ha: number | null;
  sim_gdd_total:     number | null;
  sim_lai_max:       number | null;
  sim_water_mm:      number | null;
  sim_ran_at:        string | null;
}

export const fetchSeasons = (
  fieldId: string,
  options?: { signal?: AbortSignal; expectedAuthScope?: string },
): Promise<SeasonSummary[]> => {
  const path = `/api/v1/fields/${fieldId}/seasons`;
  return (options ? kongApi.get<SeasonSummary[]>(path, options) : kongApi.get<SeasonSummary[]>(path))
    .then(r => (Array.isArray(r.data) ? r.data : []));
};

