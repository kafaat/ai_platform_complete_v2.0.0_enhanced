// fieldSeasonState — أنواع «الحقيقة التشغيليّة الموحّدة للحقل-الموسم».
// مطابقة لمخرَج api/field_season_projection.assemble_field_season_state (schema field_season_state.v1).
// صدق: كلّ حقل قد يكون null/فارغاً؛ evidence_missing يُعلن الناقص، لا رقم مُختلَق.

export interface StageRisk {
  code: string;
  severity: string; // none | low | medium | high
  reason_ar: string;
  factor: string;
}

export interface WeatherStageRisks {
  stage: string | null;
  risks: StageRisk[];
  overall_severity: string;
  requires_action: boolean;
  confidence: string;
}

export interface EoStageMismatch {
  status: string; // aligned | below_expected | above_expected | inconclusive
  severity: string;
  reason_ar: string;
  scene_quality_ok: boolean | null;
  confidence: string;
}

// النافذة الحرجة — «متى» يدخل الحقلُ طورَه الأضعف، لا «ما طورُه اليوم».
// مفاتيحُها ثابتة والغائبُ `null` صراحةً لا محذوفاً (core/gdd_phenology._window).
export interface CriticalWindow {
  status: string; // upcoming | in_window | past | insufficient_context
  stage: string | null;
  name_ar: string | null;
  start_date: string | null;
  end_date: string | null;
  lead_days: number | null;
  source: string | null; // gdd_forecast | gdd_accumulated | calendar
  confidence: string | null;
  evidence_missing: string[];
  note_ar: string | null;
}

export interface CriticalWindowCollision {
  code: string;
  severity: string; // medium | high
  lead_days: number;
  date: string | null;
  measured_tmax_c: number;
  threshold_c: number;
  exceedance_c: number;
  reason_ar: string;
}

// التصادمُ الموقوت: حرارةٌ متوقَّعة **داخل** النافذة. حرارةُ ٤٥°م قبلها أو بعدها
// ليست حدثاً — وهذا ما يفصله عن «إنذار طقس».
export interface CriticalWindowCollisions {
  window: CriticalWindow;
  status: string; // collisions | clear | insufficient_context | not_applicable
  events: CriticalWindowCollision[];
  max_severity: string; // none | low | medium | high
  requires_action: boolean;
  threshold_source: string;
  calibration: string; // uncalibrated — يُعرَض ولا يُطوى
  confidence: string | null;
  evidence_missing: string[];
  note_ar: string | null;
}

export interface FieldSeasonState {
  schema: string;
  field_id: string | null;
  season_id: string | null;
  crop: string | null;
  cultivar: string | null;
  current_stage: string | null;
  current_stage_ar: string | null;
  stage_source: string | null; // gdd | days | null
  days_after_sowing: number | null;
  accumulated_gdd: number | null;
  gdd_to_maturity: number | null;
  gdd_fraction: number | null;
  current_kc: number | null;
  calendar_status: string | null;
  water_deficit_7d_mm: number | null;
  water_deficit_14d_mm: number | null;
  water_stress_factor: number | null;
  eo_stage_mismatch: EoStageMismatch | null;
  weather_stage_risks: WeatherStageRisks | null;
  critical_window: CriticalWindow | null;
  critical_window_collisions: CriticalWindowCollisions | null;
  open_operations: number | null;
  season_confidence: string; // low | medium
  requires_review: boolean;
  evidence_used: string[];
  evidence_missing: string[];
  /** المؤشّر الذي تعذّرت قراءته ← سببه؛ فارغٌ أو غائب ⇒ لا عطل في القراءة. */
  imagery_unavailable?: { ndvi?: string; ndmi?: string };
  disclaimer_ar: string;
}
