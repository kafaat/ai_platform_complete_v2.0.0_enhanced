// FieldView Profitability — يعكس سجلّ التكاليف/الربحيّة الفعليّ المُخزَّن (farm_operations_ledger,
// v100–v102) في الواجهة. صدق صارم: يقرأ أرقاماً حقيقيّة من النقاط الخلفيّة فقط؛ الحقول الغائبة
// (null) تبقى غير معروفة «—» ولا تُملأ بصفر مُلفَّق؛ والميزة قد تكون مُعطَّلة (404) أو القاعدة
// غير مفعّلة (note_ar) فتُعرَض حالة صادقة بدل رقم مُختلَق.

/** ملخّص رقابي من /api/v1/farm-ledger/summary (summary=null عند التعطّل). */
export interface LedgerSummary {
  /** عملةُ كلّ مبلغٍ هنا؛ null حين لا كلفةَ مسجَّلة. */
  currency?: string | null;
  operation_count: number;
  /** null: عملٌ مسجَّل لا كلفةَ له بهذه العملة — ليس صفراً. وكذلك كلُّ بند. */
  total_cost: number | null;
  cost_coverage?: {
    operations_priced: number;
    operations_unpriced: number;
    operations_in_other_currencies: number;
    complete: boolean;
  };
  direct_cost: number | null;
  indirect_cost: number | null;
  cost_breakdown: Record<string, number | null>;
  /** U04: null حين لا حجمَ ماءٍ مقيساً — الغائب ليس صفراً. */
  water_volume_m3: number | null;
  water_measurement?: {
    records_total: number;
    records_measured: number;
    records_unmeasured: number;
    complete: boolean;
  };
  /** null: لم يُسجَّل قياس. */
  energy_kwh: number | null;
  diesel_liters: number | null;
  equipment_hours: number | null;
  labor_hours: number | null;
  syncable_cost: number;
  control_only: boolean;
}

export interface LedgerSummaryResponse {
  summary: LedgerSummary | null;
  note_ar?: string;
  /** يُضاف من الخطّاف عند 404 (الميزة مُعطَّلة) — لا يأتي من الخادم. */
  disabled?: boolean;
}

/** ربحيّة الموسم من /api/v1/farm-ledger/profitability/{season_id}. */
export interface ProfitabilitySummary {
  season_id: string;
  revenue: number;
  total_cost: number;
  gross_margin: number;
  margin_percent: number | null;
  yield_quantity: number | null;
  unit: string | null;
  cost_per_unit: number | null;
  revenue_per_unit: number | null;
  currency: string;
}

/** قيود من دفتر المزرعة خارج الهامش، مجموعةً بنوعها وبندها وعملتها (المبلغ نصّ عشريّ من الخادم). */
export interface ExcludedBookEntry {
  category: string;
  amount: string;
  currency: string;
  entry_type?: string;
  entries?: number;
}

/** تسميات بنود الدفتر كما يعرضها الجوّال (farm_book_text.dart). */
const BOOK_LABELS: Record<string, string> = {
  income: 'دخل', expense: 'مصروف', payment: 'سداد دين',
  seed: 'بذور', fertilizer: 'أسمدة', pesticide: 'مبيدات', labor: 'عمالة', fuel: 'وقود', water: 'ري',
  equipment: 'معدّات', transport: 'نقل', other_expense: 'مصروف آخر',
  harvest_sale: 'بيع المحصول', subsidy: 'دعم/منحة', other_income: 'دخل آخر', debt_payment: 'سداد دين',
};

export interface IncomeDisclosure {
  excluded_currencies?: string[];
  currencies?: string[];
  farm_book?: { excluded: ExcludedBookEntry[] };
  custody_review_pending?: boolean;
}

/** ما بقي خارج الهامش، كلّ مبلغ بعملته بلا جمع عبر العملات. */
export function incomeNotes(data?: IncomeDisclosure | null): string[] {
  const notes: string[] = [];
  if (data?.custody_review_pending) notes.push('تحتاج مبيعات الحيازة إلى مطابقة مع الدفتر.');
  const codes = data?.excluded_currencies ?? data?.currencies;
  if (Array.isArray(codes) && codes.length) notes.push('عملات خارج الحساب المعروض ' + codes.join('، '));
  const other = data?.farm_book?.excluded;
  if (Array.isArray(other)) {
    for (const row of other) {
      const names = [row.entry_type, row.category].filter((n): n is string => !!n).map((n) => BOOK_LABELS[n] ?? n);
      notes.push(['خارج هامش الحصاد', ...new Set(names), `${row.amount} ${row.currency}`].join(' · '));
    }
  }
  return notes;
}

export interface ProfitabilityResponse extends IncomeDisclosure {
  season_id: string;
  /** عملة غلاف التقرير الحالي؛ الردود الأقدم تسمّي العملة في الربحيّة نفسها. */
  currency?: string | null;
  profitability: ProfitabilitySummary | null;
  note_ar?: string;
  disabled?: boolean;
  /** يُضاف من الخطّاف عند 409 mixed_currency: عملات الموسم، لا مجموع عبرها (business-2). */
  mixed_currency?: string[];
}

/** بند انحراف من /api/v1/farm-ledger/variance/{season_id}. */
export interface VarianceLine {
  season_id: string;
  category: string;
  stage: string;
  planned_cost: number;
  actual_cost: number;
  variance_amount: number;
  variance_percent: number | null;
  severity: string;
  explanation: string;
}

export interface CostRecommendation {
  code: string;
  title_ar: string;
  message_ar: string;
  severity: string;
}

export interface VarianceResponse {
  season_id: string;
  currency?: string | null;
  cost_coverage?: string;
  unpriced_operations?: number;
  unpriced_in_other_currencies?: unknown[];
  variance: VarianceLine[];
  recommendations: CostRecommendation[];
  note_ar?: string;
  disabled?: boolean;
  mixed_currency?: string[];
}

export interface CostSlice {
  category: string;
  amount: number;
}

/** حالة عرض الربحيّة الصادقة: available فقط حين توجد أرقام حقيقيّة؛ وإلّا سبب صريح. */
export interface ProfitabilityView {
  available: boolean;
  reason: string | null;
  revenue: number | null;
  totalCost: number | null;
  grossMargin: number | null;
  marginPercent: number | null;
  costPerUnit: number | null;
  currency: string;
  /** موجب = ربح · سالب = خسارة · null = غير معروف. */
  profitable: boolean | null;
  /** للموسم دخل أو مصروف في دفتر المزرعة لا يدخل في الأرقام أعلاه: لا حكم رابح/خاسر. */
  incomplete: boolean;
}

/** A report may not lend the selected season or another report's currency to an amount. */
export function profitabilityScopeMatches(
  resp: ProfitabilityResponse | null | undefined,
  seasonId?: string | null,
  selectedCurrency?: string | null,
): boolean {
  if (!resp || typeof resp.season_id !== 'string' || !resp.season_id.trim() ||
    (seasonId !== undefined && resp.season_id !== seasonId)) return false;
  const p = resp.profitability;
  if (p == null) return true; // status-only replies (disabled, mixed-currency, no data)
  return p.season_id === resp.season_id && !!scopedReportCurrency(p.currency, selectedCurrency) &&
    (resp.currency === undefined || resp.currency === p.currency) &&
    [p.revenue, p.total_cost, p.gross_margin].every(Number.isFinite);
}

/** يترجم استجابة الربحيّة إلى نموذج عرض صادق (لا يخترع صفراً مكان null). */
export function summarizeProfitability(
  resp: ProfitabilityResponse | null | undefined,
  seasonId?: string | null,
  selectedCurrency?: string | null,
): ProfitabilityView {
  const matched = profitabilityScopeMatches(resp, seasonId, selectedCurrency);
  const excluded = matched && Array.isArray(resp?.farm_book?.excluded) ? resp.farm_book.excluded : [];
  const empty: ProfitabilityView = {
    available: false,
    reason: 'لا بيانات ربحيّة بعد.',
    revenue: null,
    totalCost: null,
    grossMargin: null,
    marginPercent: null,
    costPerUnit: null,
    currency: 'YER',
    profitable: null,
    incomplete: excluded.some((e) => e.entry_type !== 'payment'),
  };
  if (!resp) return empty;
  if (!matched) return { ...empty, reason: 'تعذّر إثبات موسم الربحيّة أو عملتها أو مبالغها.' };
  if (resp.disabled) return { ...empty, reason: 'سجلّ التكاليف غير مفعّل.' };
  if (resp.mixed_currency?.length) {
    return { ...empty, reason: `المبالغ مسجّلة بأكثر من عملة (${resp.mixed_currency.join('، ')}): اختر عملة العرض — لا تُجمَع عملتان.` };
  }
  if (!resp.profitability) return { ...empty, reason: resp.note_ar ?? 'لا سجلّ تكاليف/إيرادات لهذا الموسم بعد.' };
  const p = resp.profitability;
  return {
    available: true,
    reason: null,
    revenue: p.revenue,
    totalCost: p.total_cost,
    grossMargin: p.gross_margin,
    marginPercent: p.margin_percent,
    costPerUnit: p.cost_per_unit,
    currency: p.currency,
    // الهامش ناقص ما دام للموسم مال في الدفتر لا يدخل فيه.
    profitable: empty.incomplete ? null : p.gross_margin > 0 ? true : p.gross_margin < 0 ? false : null,
    incomplete: empty.incomplete,
  };
}

/** عملات ردّ 409 ``mixed_currency`` من الخادم (business-2)، وإلّا null.
 *  التقرير بعملة واحدة: الخادم يرفض الجمع عبر العملات ويسمّيها، فتختار الواجهة واحدة. */
export function mixedCurrencies(e: unknown): string[] | null {
  const res = (e as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  const detail = res?.data?.detail as { code?: unknown; currencies?: unknown } | undefined;
  if (res?.status !== 409 || detail?.code !== 'mixed_currency' || !Array.isArray(detail.currencies)) return null;
  const list = detail.currencies.filter((c): c is string => typeof c === 'string' && c.trim() !== '');
  return list.length ? list : null;
}

/** يرتّب تفصيل التكلفة تنازليّاً (أكبر بند أولاً)؛ يتجاهل البنود الصفريّة/السالبة. */
export function rankCostBreakdown(breakdown: Record<string, number | null> | null | undefined): CostSlice[] {
  if (!breakdown) return [];
  return Object.entries(breakdown)
    .map(([category, amount]) => ({ category, amount: Number(amount) || 0 }))
    .filter((s) => s.amount > 0)
    .sort((a, b) => b.amount - a.amount);
}

/** ما لا يشمله مجموعُ الكلفة؛ null حين يشمل كلَّ العمل أو لم يقل الخادمُ شيئاً. */
export function costCoverageNote(summary: LedgerSummary | null | undefined): string | null {
  const c = summary?.cost_coverage;
  if (!c || c.complete) return null;
  const parts = [
    c.operations_unpriced > 0 ? `${c.operations_unpriced} بلا كلفة مسجَّلة` : '',
    c.operations_in_other_currencies > 0 ? `${c.operations_in_other_currencies} بعملة أخرى` : '',
  ].filter(Boolean);
  return `الكلفة لا تشمل كلَّ العمل: من ${summary.operation_count} عمليّة، ${parts.join('، و')}.`;
}

/** Currency must come from the amount's own response, not a neighbouring report. */
export function scopedReportCurrency(ownerCurrency: unknown, selectedCurrency?: string | null): string | null {
  return typeof ownerCurrency === 'string' && /^[A-Z]{3}$/.test(ownerCurrency) &&
    (!selectedCurrency || selectedCurrency === ownerCurrency) ? ownerCurrency : null;
}

/** A variance and its recommendations belong to one explicitly identified season and currency. */
export function scopedSeasonVariance(
  response: VarianceResponse | null | undefined,
  seasonId: string | null | undefined,
  selectedCurrency: string | null | undefined,
): (VarianceResponse & { currency: string }) | null {
  const currency = scopedReportCurrency(response?.currency, selectedCurrency);
  if (!response || !seasonId || response.season_id !== seasonId || !currency ||
    response.disabled || response.mixed_currency?.length || !Array.isArray(response.variance) ||
    response.variance.some((row) => !row || row.season_id !== seasonId || !Number.isFinite(row.variance_amount))) return null;
  return { ...response, currency };
}

/** أعلى الانحرافات بالقيمة المطلقة (أهمّها للانتباه) — الأكبر أثراً أولاً. */
export function topVariances(variance: VarianceLine[] | null | undefined, limit = 3): VarianceLine[] {
  if (!Array.isArray(variance)) return [];
  return [...variance]
    .sort((a, b) => Math.abs(b.variance_amount) - Math.abs(a.variance_amount))
    .slice(0, limit);
}

// ── الحالة الاقتصاديّة العميقة (/farm-ledger/economic-state) + سعر التعادل ──

export interface EfficiencyRecommendation {
  code: string;
  title_ar: string;
  message_ar: string;
  severity: string;
}

export interface EconomicStateBody {
  season_id: string;
  status: string;
  total_cost: number;
  direct_cost: number;
  indirect_cost: number;
  revenue: number | null;
  gross_margin: number | null;
  cost_per_ha: number | null;
  water_m3_per_ha: number | null;
  water_cost_per_m3: number | null;
  energy_kwh_per_m3: number | null;
  budget_variance_status: string;
  profitability_status: string | null;
  recommendations: EfficiencyRecommendation[];
}

export interface EconomicStateResponse extends IncomeDisclosure {
  currency?: string | null;
  cost_coverage?: string;
  unpriced_operations?: number;
  incomplete_categories?: unknown[];
  unpriced_in_other_currencies?: unknown[];
  area_evidence?: { source: string | null; area_ha: number | null };
  season_id: string;
  economic_state: EconomicStateBody | null;
  note_ar?: string;
  disabled?: boolean;
  mixed_currency?: string[];
}

/** Monetary and physical intensities must at least be bound to the selected season. */
export function economicStateScopeMatches(
  response: EconomicStateResponse | null | undefined,
  seasonId?: string | null,
): boolean {
  return !!response && typeof response.season_id === 'string' && !!response.season_id.trim() &&
    (seasonId === undefined || response.season_id === seasonId) &&
    (!response.economic_state || response.economic_state.season_id === response.season_id) &&
    !response.disabled && !response.mixed_currency?.length;
}

/** Use only the season owner's scoped, priced cost and area evidence for break-even. */
export function seasonBreakEvenInputs(
  response: EconomicStateResponse | null | undefined,
  selectedCurrency: string | null | undefined,
): { areaHa: number; totalCost: number; currency: string } | null {
  const state = response?.economic_state;
  const currency = response?.currency;
  const area = response?.area_evidence;
  if (!response || !state || response.disabled || response.mixed_currency?.length ||
      state.season_id !== response.season_id || !currency || !/^[A-Z]{3}$/.test(currency) ||
      (selectedCurrency && currency !== selectedCurrency)) return null;
  if (response.cost_coverage !== 'recorded_operations' || response.unpriced_operations !== 0 ||
      !Array.isArray(response.incomplete_categories) || response.incomplete_categories.length ||
      !Array.isArray(response.unpriced_in_other_currencies) || response.unpriced_in_other_currencies.length ||
      !Array.isArray(response.farm_book?.excluded) ||
      response.farm_book.excluded.some((entry) => entry.entry_type !== 'income' && entry.entry_type !== 'payment')) return null;
  if (!area?.source || typeof area.area_ha !== 'number' || !Number.isFinite(area.area_ha) || area.area_ha <= 0 ||
      !Number.isFinite(state.total_cost) || state.total_cost <= 0 ||
      state.cost_per_ha == null || !Number.isFinite(state.cost_per_ha) || state.cost_per_ha < 0) return null;
  return { areaHa: area.area_ha, totalCost: state.total_cost, currency };
}

export interface EconomicIntensity {
  label: string;
  value: string;
}

const BUDGET_STATUS_AR: Record<string, string> = {
  normal: 'ضمن الموازنة',
  watch: 'انحراف يُراقَب',
  critical: 'انحراف حرج',
  not_available: 'لا موازنة بعد',
};

export function budgetStatusLabel(status: string | null | undefined): string {
  return status ? (BUDGET_STATUS_AR[status] ?? status) : '—';
}

/** كثافات الوحدة الحقيقيّة من الحالة الاقتصاديّة — الغائب يسقط (لا صفر مُلفَّق). */
export function economicIntensities(state: EconomicStateBody | null | undefined, currency: string | null = 'YER'): EconomicIntensity[] {
  if (!state) return [];
  const out: EconomicIntensity[] = [];
  if (currency != null && state.cost_per_ha != null) out.push({ label: 'تكلفة/هـ', value: formatMoney(state.cost_per_ha, currency) });
  // U04: الصفرُ المقيس بيانات (لا ماء) ويختلف عن null (لا قياس) — لا يُخفى (Copilot على #1001).
  if (state.water_m3_per_ha != null) {
    out.push({ label: 'ماء م³/هـ', value: String(Math.round(state.water_m3_per_ha)) });
  }
  if (currency != null && state.water_cost_per_m3 != null) out.push({ label: 'تكلفة الماء/م³', value: formatMoney(state.water_cost_per_m3, currency) });
  if (state.energy_kwh_per_m3 != null) out.push({ label: 'طاقة كو.س/م³', value: state.energy_kwh_per_m3.toFixed(2) });
  return out;
}

export interface BreakEvenResponse {
  supported: boolean;
  total_yield_t?: number;
  break_even_price_per_t?: number;
  advice_ar?: string;
  message_ar?: string;
  disclaimer_ar?: string;
}

/** تنسيق مبلغ صادق: null ⇒ «—» (لا صفر مُلفَّق)؛ وإلّا رقم مقرَّب + عملة. */
export function formatMoney(value: number | null | undefined, currency = 'YER'): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const rounded = Math.round(value);
  return `${rounded.toLocaleString('en-US')} ${currency}`;
}

/** تنسيق نسبة مئويّة صادق: null ⇒ «—». */
export function formatPercent(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value.toFixed(1)}٪`;
}

/** Keep a successful read from the current query key after a transient refetch
 * failure. Placeholder data or an authorization/not-found response is never current evidence. */
export function financialQueryData<T>(query: {
  data?: T;
  isError: boolean;
  isRefetchError: boolean;
  isPlaceholderData: boolean;
  error?: unknown;
}): T | null {
  if (query.isPlaceholderData) return null;
  if (query.isError) {
    if (!query.isRefetchError) return null;
    const error = query.error as { response?: { status?: number } } | null | undefined;
    const status = error?.response?.status;
    if (typeof status === 'number' && status >= 400 && status < 500) return null;
  }
  return query.data ?? null;
}
