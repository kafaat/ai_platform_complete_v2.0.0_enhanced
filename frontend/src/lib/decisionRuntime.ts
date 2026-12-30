// Decision Runtime Console — يعكس محرّك توزيع القرار المحروس المُخزَّن (dispatch
// decisions/queue/ledger + policies) في الواجهة — كان 20 مساراً بلا أيّ قارئ (P0
// في تدقيق المستخدم). صدق: الحالات (blocked/pending_approval/ready) والخروق
// والأسباب كلّها من الخادم؛ الميزة خلف علم SAHOOL_DECISION_DISPATCH (404 ⇒ حالة
// «غير مفعّلة» صادقة)؛ والكونسول قراءة + معاينة dry-run فقط — التنفيذ الفعليّ يبقى
// عبر مسار الموافقات/المشغِّل (فلسفة v58: mutating يتطلّب موافقة).

export interface DispatchDecision {
  decision_id: string;
  recommendation_id: string;
  action_type: string;
  field_id: string | null;
  state: 'blocked' | 'pending_approval' | 'ready' | string;
  risk_level: string;
  required_approvals: number;
  approvals_collected: number;
  halt_breaches: unknown[];
  warn_breaches: unknown[];
  reason_ar: string | null;
  exec_status: string | null;
  created_at: string | null;
}

export interface DispatchQueueResponse {
  selective_handoff?: boolean;
  queued: DispatchDecision[];
  queue_kind?: 'legacy_human_notifications';
  legacy_writes_retired?: boolean;
  count: number;
  disabled?: boolean;
}

export interface DispatchDecisionsResponse {
  decisions?: DispatchDecision[];
  count?: number;
  disabled?: boolean;
}

export interface LedgerEntry {
  ledger_id: string;
  decision_id: string | null;
  action_type: string | null;
  field_id: string | null;
  channel: string | null;
  outcome: string | null;
  note_ar: string | null;
  recorded_at: string | null;
}

export interface DecisionLedgerResponse {
  ledger: LedgerEntry[];
  count: number;
  disabled?: boolean;
}

export interface DecisionPolicy {
  policy_id: string;
  name: string;
  scope: Record<string, unknown>;
  effect: Record<string, unknown>;
  priority: number;
  enabled: boolean;
  created_at: string | null;
}

export interface DecisionPoliciesResponse {
  policies: DecisionPolicy[];
  count: number;
  disabled?: boolean;
}

/** طلب المعاينة (dry-run) — نفس عقد الخادم؛ risk مجهول يعامله الخادم CRITICAL. */
export interface DispatchEvaluateInput {
  recommendation_id: string;
  action_type: string;
  risk_level: string;
  field_id?: string | null;
  approvals_collected?: number;
  has_governing_data?: boolean;
  pesticide_phi_satisfied?: boolean | null;
  zone_factor_calibrated?: boolean;
}

export interface DispatchAudit {
  state?: string;
  halt_breaches?: unknown[];
  warn_breaches?: unknown[];
  required_approvals?: number;
  approvals_collected?: number;
  reason_ar?: string | null;
  dry_run?: boolean;
  [k: string]: unknown;
}

const STATE_AR: Record<string, string> = {
  blocked: 'محجوب',
  pending_approval: 'بانتظار موافقة',
  ready: 'جاهز',
};

export function dispatchStateLabel(state: string | null | undefined): string {
  return state ? (STATE_AR[state] ?? state) : '—';
}

export function dispatchStateColor(state: string | null | undefined): string {
  if (state === 'ready') return '#86efac';
  if (state === 'pending_approval') return '#fde68a';
  if (state === 'blocked') return '#fca5a5';
  return '#64748b';
}

export interface DecisionsOverview {
  total: number;
  blocked: number;
  pendingApproval: number;
  ready: number;
}

/** عدّادات حالات القرارات من الخادم كما هي — حالة غريبة تُحصى في total فقط. */
export function summarizeDecisions(decisions: DispatchDecision[] | null | undefined): DecisionsOverview {
  const o: DecisionsOverview = { total: 0, blocked: 0, pendingApproval: 0, ready: 0 };
  for (const d of decisions ?? []) {
    o.total += 1;
    if (d.state === 'blocked') o.blocked += 1;
    else if (d.state === 'pending_approval') o.pendingApproval += 1;
    else if (d.state === 'ready') o.ready += 1;
  }
  return o;
}

// ── قياس نتيجة القرار (/api/v1/outcome/measure) — يغلق حلقة القرار ⇒ الأثر ──

export interface OutcomeMetric {
  key: string;
  status: string; // followed|under|over · better|as_predicted|worse · met|above|below · needs_data
  label_ar: string;
  planned?: number | null;
  actual?: number | null;
  expected?: number | null;
  delta?: number | null;
  ratio?: number | null;
}

export interface OutcomeMeasureInput {
  field_id?: string | null;
  decision_id?: string | null;
  planned: {
    recommended_irrigation_mm?: number | null;
    predicted_stress_days?: number | null;
    expected_yield_t_ha?: number | null;
    season_budget_mm?: number | null;
  };
  actual: {
    actual_irrigation_mm?: number | null;
    observed_stress_days?: number | null;
    actual_yield_t_ha?: number | null;
    actual_water_used_mm?: number | null;
  };
}

export interface OutcomeMeasureResponse {
  metrics: OutcomeMetric[];
  n_evaluated: number;
  n_success: number;
  data_completeness: number;
  calibrated: boolean;
  warnings_ar: string[];
  field_id?: string | null;
  decision_id?: string | null;
}

// ألوان حالات الخادم — الإيجابيّ أخضر، المقبول أصفر، السلبيّ أحمر، الناقص محايد.
const OUTCOME_TONE: Record<string, string> = {
  followed: '#86efac', better: '#86efac', met: '#86efac', above: '#86efac',
  as_predicted: '#fde68a', under: '#fdba74', over: '#fdba74',
  worse: '#fca5a5', below: '#fca5a5',
  needs_data: '#64748b',
};

export function outcomeStatusColor(status: string | null | undefined): string {
  return status ? (OUTCOME_TONE[status] ?? '#64748b') : '#64748b';
}

/** يبني مدخل القياس من نصوص النموذج — القيم الفارغة تبقى غائبة (الخادم يقول
 *  needs_data للناقص بصدق؛ لا نحوّل الفراغ صفراً). */
export function buildOutcomeInput(fields: {
  fieldId?: string | null;
  decisionId?: string;
  recommendedIrrigationMm?: string;
  actualIrrigationMm?: string;
  expectedYieldTHa?: string;
  actualYieldTHa?: string;
}): OutcomeMeasureInput {
  const num = (v: string | undefined): number | undefined => {
    const n = Number(String(v ?? '').trim());
    return String(v ?? '').trim() !== '' && Number.isFinite(n) ? n : undefined;
  };
  const input: OutcomeMeasureInput = { planned: {}, actual: {} };
  if (fields.fieldId) input.field_id = fields.fieldId;
  if (fields.decisionId?.trim()) input.decision_id = fields.decisionId.trim();
  const ri = num(fields.recommendedIrrigationMm);
  if (ri !== undefined) input.planned.recommended_irrigation_mm = ri;
  const ey = num(fields.expectedYieldTHa);
  if (ey !== undefined) input.planned.expected_yield_t_ha = ey;
  const ai = num(fields.actualIrrigationMm);
  if (ai !== undefined) input.actual.actual_irrigation_mm = ai;
  const ay = num(fields.actualYieldTHa);
  if (ay !== undefined) input.actual.actual_yield_t_ha = ay;
  return input;
}
