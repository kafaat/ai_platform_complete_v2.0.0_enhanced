import { kongApi } from './client';

export interface FieldRecommendationInput {
  field_id: string;
  farm_id?: string;
  crop: string;
  current_indicators?: Record<string, unknown>;
  growth_stage?: string;
  district_id?: string;
}
export interface RecommendationResult {
  delivered: boolean;
  snapshot_id?: string;
  requires_review?: boolean;
  field_id?: string;
  season_id?: string | null;
  persisted?: boolean;
  rec_id?: string;
  // مخرجات المحرّك الحقيقيّ: {status, headline, quality_grade, confidence, ...}
  recommendation?: Record<string, unknown>;
  cross_reference_count?: number;
  cross_reference_note_ar?: string;
  model_versions_count?: number;
  timestamp?: string;
  reason_ar?: string; // عند delivered=false (محجوب/مرفوض)
}

export type RecommendationCategory = 'irrigation' | 'fertilizer' | 'disease' | 'yield';
export type RecommendationPriority = 'high' | 'medium' | 'low';

export interface FieldRecommendation {
  category:  RecommendationCategory | string;
  priority:  RecommendationPriority | string;
  title_ar:  string;
  detail_ar: string;
  source:    string;
  requires_review?: boolean;
  safety?:   boolean;   // توصية سلامة (تُبرَز) — تُرسلها الخلفيّة (recommendations_hub)
}

// حالة الحقل القانونيّة المُرفقة بالتوصيات (تُرسلها الخلفيّة أصلاً — Provenance UX).
export interface RecFieldState {
  validity?:         string;
  execution_mode?:   string;
  confidence_level?: string | null;  // high | medium | low | none — نصّ لا رقم
  reasons_ar?:       string[];
}

export interface EngineResult {
  id: string;
  status: 'ready' | 'missing_data' | 'failed' | 'unavailable' | 'disabled' | 'not_applicable' | 'no_action' | 'blocked';
  missing: string[];
  reason_code?: string;
}

export interface FieldFacts {
  schema: 'field_facts.v1';
  facts_id: string;
  field_id: string;
  season_id: string | null;
  observed: Record<string, {
    source: 'owner' | 'auto' | 'derived' | 'manual';
    values: Record<string, unknown>;
    unit: string;
    observed_at: string | null;
  }>;
  withheld: Record<string, string>;
  context_only: string[];
  missing: string[];
  blocking: string[];
}

export type ScientificAssessment = {
  schema: 'measurement_science.v1'; facts_id: string; decision_authority: 'none'; calibrated: false;
  analyses: {engine:string; label_ar:string; status:string; inputs:string[]; missing:string[];
    note_ar:string; outputs:{key:string;label_ar:string;value:number|string;unit:string}[]}[];
};
export interface FieldRecommendationsResult {
  scientific_assessment?: ScientificAssessment;
  field_facts?: FieldFacts;
  season_id?: string | null;
  snapshot_id?: string;
  engine_results?: EngineResult[];
  completeness?: 'partial' | 'complete';
  field_id:           string;
  crop:               string | null;
  stage:              string;
  weather_available:  boolean;
  recommendations:    FieldRecommendation[];
  requires_review?:   boolean;        // execution_mode != auto ⇒ مراجعة بشريّة
  field_state?:       RecFieldState;
}

// Optional evidence must be scoped independently. Invalid metadata cannot cancel
// otherwise usable recommendations or become a zero count in the summary.
export function scopedFieldFacts(data: FieldRecommendationsResult, fieldId: string, seasonId: string) {
  const facts = data.field_facts;
  const code = (v: unknown) => typeof v === 'string' && /^[A-Z]{1,2}[1-9][0-9]?[ab]?$/.test(v);
  if (!fieldId || !seasonId || data.field_id !== fieldId || data.season_id !== seasonId ||
      facts?.schema !== 'field_facts.v1' || facts.field_id !== fieldId || facts.season_id !== seasonId ||
      typeof facts.facts_id !== 'string' || !/^[a-f0-9]{64}$/.test(facts.facts_id) ||
      ![facts.missing, facts.blocking, facts.context_only].every(a =>
        Array.isArray(a) && a.every(code) && new Set(a).size === a.length) ||
      !facts.blocking.every(c => facts.missing.includes(c)) ||
      !facts.observed || typeof facts.observed !== 'object' || Array.isArray(facts.observed) ||
      !Object.entries(facts.observed).every(([c, row]) => code(c) && !facts.missing.includes(c) &&
        ['owner', 'auto', 'manual', 'derived'].includes(row?.source) && row.values &&
        typeof row.values === 'object' && !Array.isArray(row.values) && typeof row.unit === 'string')) return;
  return facts;
}

interface RequestScope {
  expectedAuthScope?: string;
  seasonId?: string;
}

export class RecommendationError extends Error {}
export class RecommendationConflict extends RecommendationError {}
export class RecommendationInputsMissing extends RecommendationError {}

function assertScope(data: RecommendationResult | FieldRecommendationsResult, fieldId: string, seasonId?: string) {
  if ((data.field_id !== undefined && data.field_id !== fieldId)
    || (seasonId && data.season_id != null && data.season_id !== seasonId)) {
    throw new RecommendationError('تغيّر الحقل أو الموسم. تحقّق من الاختيار وحدّث بيانات الحقل.');
  }
}

export async function getFieldRecommendation(payload: FieldRecommendationInput, scope: RequestScope & { idempotencyKey?: string } = {}): Promise<RecommendationResult> {
  const { status, data } = await kongApi.post<RecommendationResult & { detail?: unknown }>(
    '/api/v1/recommendations/for-field', payload,
    {
      expectedAuthScope: scope.expectedAuthScope,
      headers: scope.idempotencyKey ? { 'Idempotency-Key': scope.idempotencyKey } : undefined,
      validateStatus: s => [200, 403, 409, 422, 501, 503].includes(s),
    },
  );
  // A server refusal (detail) must not become a purported agricultural result.
  if (status === 403) throw new RecommendationError('لا تملك صلاحية طلب توصية لهذا الحقل.');
  if (status === 409 && data?.detail === 'field_context_changed') {
    throw new RecommendationConflict('تغيّر سياق الحقل. حدّث بيانات الموسم قبل طلب توصية جديدة.');
  }
  if (status === 409) throw new RecommendationConflict('تعارض الطلب مع محاولة سابقة. تحقّق من السجل قبل تغيير المدخلات.');
  if (status === 422 && data?.detail === 'crop_mismatch') {
    throw new RecommendationError('المحصول المختار لا يطابق الموسم النشط.');
  }
  if (status === 501) throw new RecommendationError('المحرّك غير متاح لهذا النوع من التوصيات.');
  if (status === 503 && ['recommendation_store_required', 'recommendation_not_stored'].includes(String(data?.detail))) {
    throw new RecommendationError('تعذّر حفظ التوصية في السجل. أعد المحاولة بالمفتاح نفسه.');
  }
  if (status === 503) throw new RecommendationError('تعذّرت خدمة التوصية مؤقتاً.');
  if (status === 422 && (data?.detail !== undefined || data?.delivered !== false)) {
    throw new RecommendationError(data?.detail === 'field_not_in_farm'
      ? 'الحقل لا يتبع المزرعة المحددة.' : 'تحقّق من بيانات الحقل والموسم قبل طلب التوصية.');
  }
  if (typeof data?.delivered !== 'boolean') throw new RecommendationError('استجابة محرّك التوصية غير مكتملة.');
  assertScope(data, payload.field_id, scope.seasonId);
  return data;
}

export async function fetchFieldRecommendations(
  fieldId: string, { seasonId, ...config }: RequestScope & {signal?: AbortSignal} = {},
): Promise<FieldRecommendationsResult> {
  const { data, status, headers } = await kongApi.get<FieldRecommendationsResult>(
    `/api/v1/fields/${encodeURIComponent(fieldId)}/recommendations`,
    { ...config, validateStatus: s => s === 200 || s === 503 },
  );
  if (status === 503) {
    const reason = headers?.['x-recommendation-reason'];
    if (reason === 'engines_disabled') throw new RecommendationError('محرّكات التوصية معطّلة في الإعدادات.');
    if (reason === 'insufficient_inputs') throw new RecommendationInputsMissing('بيانات الحقل غير كافية. راجع موقع الحقل والموسم والقياسات المتاحة.');
    if (reason === 'engines_unavailable') throw new RecommendationError('محرّكات التوصية غير متاحة مؤقتاً.');
    throw new RecommendationError('خدمة التوصية غير متاحة مؤقتاً.');
  }
  if (data?.field_id !== fieldId) throw new RecommendationError('تعذّر تأكيد هوية الحقل.');
  assertScope(data, fieldId, seasonId);
  return data;
}
