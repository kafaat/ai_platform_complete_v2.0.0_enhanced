// SAHOOL — decision explain normalizer domain module
// Pure helpers that turn the raw /explain chain (api/decision_explain.py::explain_decision)
// into display signals, constraints and the final block. Moved out of services/api.ts so the
// facade stays under its line budget (tests_v9/test_wave3_arch_ops_hygiene.py).

import type { DecisionConstraint, DecisionSignal } from '../api';

// شكل ردّ /explain الخام كما يبنيه الخادم: api/decision_explain.py::explain_decision.
// signals وconfidence وconstraints **كائنات** لا مصفوفات/أرقام (عقد P1-1، مُثبَّت بـ
// tests_v9/test_ui_contract_p1_server_fixtures.py). كلّ الحقول دفاعيّة.
export type RawRisk = { key?: string | null; label_ar?: string | null; level_ar?: string | null };
export interface RawExplainChain {
  confidence?: { value?: number | null; data_quality?: string | null; present?: boolean } | null;
  signals?: {
    water?:        { present?: boolean; needs_irrigation?: boolean | null; depletion_mm?: number | null; deficit_mm?: number | null };
    nutrient?:     { present?: boolean; stage?: string | null; remaining_need_kg_ha?: number | null };
    phenology?:    { present?: boolean; stage?: string | null; past_maturity?: boolean | null };
    risks?:        RawRisk[];
    stress_flags?: { code?: string | null; label_ar?: string | null }[];
  } | null;
  policy?: {
    present?:    boolean;
    resolved?:   string | null;
    applied?:    string | null;
    auto?:       boolean | null;
    reasons_ar?: string[];
  } | null;
  constraints?: {
    max_application_mm?: number | null;
    season_budget_mm?:   number | null;
    budget_exhausted?:   boolean | null;
    active_risks?:       RawRisk[];
    economic_status?:    string | null;
  } | null;
  final?:              Record<string, unknown> | null;
  calibrated?:         boolean;
  has_decision_value?: boolean;
}

export const _isObj = (v: unknown): v is Record<string, unknown> =>
  !!v && typeof v === 'object' && !Array.isArray(v);
export const _num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);

// إشارات العرض من كتلة signals الخادميّة: تُضاف القيمة الحاضرة فقط (لا اختلاق).
export function _explainSignals(ex: RawExplainChain): DecisionSignal[] {
  const out: DecisionSignal[] = [];
  const push = (key: string, label_ar: string, value: unknown, status: string) => {
    if (value !== null && value !== undefined && value !== '') out.push({ key, label_ar, value, status });
  };
  const sig = _isObj(ex.signals) ? ex.signals : {};
  const water = _isObj(sig.water) ? sig.water : {};
  push('needs_irrigation', 'حاجة الريّ', water.needs_irrigation,
    water.needs_irrigation === true ? 'warn' : 'ok');
  push('depletion_mm', 'استنزاف الرطوبة (مم)', _num(water.depletion_mm), 'info');
  push('deficit_mm', 'العجز المائيّ (مم)', _num(water.deficit_mm), 'info');
  const nutrient = _isObj(sig.nutrient) ? sig.nutrient : {};
  push('nutrient_stage', 'مرحلة التغذية', nutrient.stage, 'info');
  push('remaining_need_kg_ha', 'احتياج تسميد متبقٍّ (كجم/هكتار)', _num(nutrient.remaining_need_kg_ha), 'info');
  const pheno = _isObj(sig.phenology) ? sig.phenology : {};
  push('phenology_stage', 'المرحلة الفينولوجيّة', pheno.stage, 'info');
  push('past_maturity', 'تجاوز النضج', pheno.past_maturity, pheno.past_maturity === true ? 'risk' : 'ok');
  const conf = _isObj(ex.confidence) ? ex.confidence : {};
  push('data_quality', 'جودة البيانات', conf.data_quality, 'info');
  for (const r of Array.isArray(sig.risks) ? sig.risks : []) {
    if (_isObj(r)) push(String(r.key ?? 'risk'), String(r.label_ar ?? r.key ?? 'مخاطرة'), r.level_ar ?? null, 'risk');
  }
  for (const f of Array.isArray(sig.stress_flags) ? sig.stress_flags : []) {
    if (_isObj(f)) push(String(f.code ?? 'stress'), String(f.label_ar ?? f.code ?? 'إجهاد'), 'مُفعَّل', 'warn');
  }
  return out;
}

// قيود العرض من كتلة constraints الخادميّة (السقف الغائب None لا يُعرَض قيداً).
export function _explainConstraints(ex: RawExplainChain): DecisionConstraint[] {
  const c = _isObj(ex.constraints) ? ex.constraints : {};
  const out: DecisionConstraint[] = [];
  const push = (key: string, label_ar: string, value: unknown) => {
    if (value !== null && value !== undefined && value !== '') out.push({ key, label_ar, value });
  };
  push('max_application_mm', 'سقف التطبيق (مم)', _num(c.max_application_mm));
  push('season_budget_mm', 'ميزانيّة الموسم (مم)', _num(c.season_budget_mm));
  push('budget_exhausted', 'الميزانيّة مستنفدة', typeof c.budget_exhausted === 'boolean' ? c.budget_exhausted : null);
  push('economic_status', 'الحالة الاقتصاديّة', c.economic_status);
  for (const r of Array.isArray(c.active_risks) ? c.active_risks : []) {
    if (_isObj(r)) push(`risk:${String(r.key ?? '')}`, String(r.label_ar ?? r.key ?? 'مخاطرة'), r.level_ar ?? null);
  }
  return out;
}

// القرار النهائيّ: كتلة final كما هي بلا مفاتيح الحضور الداخليّة (present) ولا القيم الغائبة.
export function _explainFinal(ex: RawExplainChain): Record<string, unknown> {
  const f = _isObj(ex.final) ? ex.final : {};
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(f)) {
    if (k === 'present' || v === null || v === undefined) continue;
    if (k === 'fertilization' && _isObj(v)) {
      if (v.action_ar != null) out.fertilization = v.action_ar;
      continue;
    }
    out[k] = v;
  }
  return out;
}
