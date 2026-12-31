import { useMemo, useState } from 'react';
import { Wallet, TrendingUp, TrendingDown, AlertTriangle, Scale, Gauge } from 'lucide-react';
import {
  incomeNotes,
  summarizeProfitability,
  profitabilityScopeMatches,
  economicStateScopeMatches,
  costCoverageNote,
  rankCostBreakdown,
  topVariances,
  scopedReportCurrency,
  scopedSeasonVariance,
  formatMoney,
  formatPercent,
  economicIntensities,
  seasonBreakEvenInputs,
  budgetStatusLabel,
  type EconomicStateResponse,
  type LedgerSummaryResponse,
  type ProfitabilityResponse,
  type VarianceResponse,
} from '../../lib/fieldProfitability';
import { useBreakEven } from '../../hooks/useApi';
import { T } from '../ds';

interface Props {
  hasSeason: boolean;
  /** المعرّف الذي طلب به سجلّ الموسم؛ يمنع عرض انحراف من موسم آخر. */
  seasonId?: string | null;
  profitability?: ProfitabilityResponse | null;
  summary?: LedgerSummaryResponse | null;
  variance?: VarianceResponse | null;
  /** الحالة الاقتصاديّة العميقة (كثافات وحدة + حالة موازنة + توصيات كفاءة). */
  economicState?: EconomicStateResponse | null;
  /** مساحة الحقل (هـ) — لأداة سعر التعادل مع تكلفة السجلّ الفعليّة. */
  areaHa?: number | null;
  loading?: boolean;
  /** Read failed: displayed values, if any, belong to the last successful same-scope read. */
  readFailed?: boolean;
  /** عملات الموسم حين يرفض الخادم الجمع عبرها (409 mixed_currency). */
  currencies?: string[] | null;
  /** عملة العرض المختارة (null = عملة الموسم الوحيدة). */
  currency?: string | null;
  onCurrencyChange?: (currency: string) => void;
}

const CATEGORY_LABEL: Record<string, string> = {
  labor: 'عمالة',
  water: 'ريّ',
  energy: 'طاقة',
  fertilizer: 'تسميد',
  seed: 'بذار',
  pesticide: 'مكافحة',
  equipment: 'معدّات',
  fuel: 'وقود',
  overhead: 'غير مباشرة',
  administration: 'إدارة',
  uncategorized: 'غير مصنَّف',
};
const catLabel = (c: string) => CATEGORY_LABEL[c] ?? c;

/** ربحيّة الموسم: تعكس التكاليف/الإيرادات الفعليّة المُخزَّنة في سجلّ العمليّات (v100–v102).
 *  صدق: أرقام حقيقيّة فقط · «—» للمجهول · حالة صريحة عند تعطّل الميزة أو غياب السجلّ. */
export default function SeasonProfitabilityCard({ hasSeason, seasonId, profitability, summary, variance, economicState, loading, readFailed, currencies, currency, onCurrencyChange }: Props) {
  const view = summarizeProfitability(profitability, seasonId, currency);
  const scopedProfitability = profitabilityScopeMatches(profitability, seasonId, currency) ? profitability : null;
  const notes = incomeNotes(scopedProfitability);
  const slices = rankCostBreakdown(summary?.summary?.cost_breakdown);
  const scopedVariance = scopedSeasonVariance(variance, seasonId, currency);
  const vars = topVariances(scopedVariance?.variance);
  const topRec = scopedVariance?.recommendations?.[0] ?? null;
  const unboundVariance = !scopedVariance && !!(variance?.variance?.length || variance?.recommendations?.length);
  const partialVariance = scopedVariance?.cost_coverage === 'partial' || !!scopedVariance?.unpriced_in_other_currencies?.length;
  const ledgerCost = summary?.summary?.total_cost ?? null;
  const opCount = summary?.summary?.operation_count ?? 0;
  // The ledger's amounts are in the ledger answer's currency; the margin may have named none.
  const ledgerCurrency = scopedReportCurrency(summary?.summary?.currency, currency);
  const unboundLedger = !ledgerCurrency && (ledgerCost != null || slices.length > 0);
  const ledgerMoney = (value: number | null) => ledgerCurrency ? formatMoney(value, ledgerCurrency) : '—';
  const coverageNote = costCoverageNote(summary?.summary);
  const disabled = !!scopedProfitability?.disabled || !!summary?.disabled;

  // الحالة الاقتصاديّة العميقة: كثافات وحدة حقيقيّة + حالة موازنة + أوّل توصية كفاءة.
  const scopedEconomicState = economicStateScopeMatches(economicState, seasonId) ? economicState : null;
  const eco = scopedEconomicState?.economic_state ?? null;
  // Unit intensities belong to the economic-state owner, not the profitability display fallback.
  const intensityCurrency = scopedReportCurrency(scopedEconomicState?.currency, currency);
  const intensities = economicIntensities(eco, intensityCurrency);
  const effRec = eco?.recommendations?.[0] ?? null;

  // سعر التعادل من تكلفة ومساحة المالك الموثّقتين، لا من مجموع جزئيّ أو مساحة الواجهة.
  const breakEvenInputs = hasSeason && !loading && !disabled && !readFailed ? seasonBreakEvenInputs(scopedEconomicState, currency) : null;
  const [yieldInput, setYieldInput] = useState('');
  const yieldTPerHa = useMemo(() => {
    const v = Number(yieldInput);
    return yieldInput.trim() !== '' && Number.isFinite(v) && v > 0 ? v : null;
  }, [yieldInput]);
  const breakEvenQ = useBreakEven(breakEvenInputs?.areaHa ?? null, yieldTPerHa, breakEvenInputs?.totalCost ?? null);

  return (
    <section className="mb-3 rounded-2xl border p-3" style={{ borderColor: T.line, background: 'rgba(2,6,23,.35)' }} data-testid="season-profitability" aria-label="ربحيّة الموسم">
      <div className="flex items-center justify-between gap-2 mb-2">
        <span className="inline-flex items-center gap-2 text-sm font-bold" style={{ color: T.ink }}>
          <Wallet className="w-4 h-4 text-emerald-300" aria-hidden="true" /> ربحيّة الموسم (سجلّ فعليّ)
        </span>
        {hasSeason && !loading && !disabled && !readFailed && view.available && view.profitable != null && (
          <span className="inline-flex items-center gap-1 text-[11px] font-bold" style={{ color: view.profitable ? '#86efac' : '#fca5a5' }}>
            {view.profitable ? <TrendingUp className="w-3.5 h-3.5" aria-hidden="true" /> : <TrendingDown className="w-3.5 h-3.5" aria-hidden="true" />}
            {view.profitable ? 'رابح' : 'خاسر'}
          </span>
        )}
      </div>

      {hasSeason && onCurrencyChange && (currencies?.length || currency) ? (
        <label className="mb-2 flex items-center gap-2 text-[11px]" style={{ color: T.muted }}>
          عملة العرض
          <select
            value={currency ?? ''}
            onChange={(e) => { if (e.target.value) onCurrencyChange(e.target.value); }}
            className="rounded border bg-transparent px-1"
            style={{ borderColor: T.line, color: T.ink }}
            data-testid="season-profitability-currency"
          >
            {!currency && <option value="">—</option>}
            {(currencies?.length ? currencies : [currency as string]).map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
      ) : null}

      {hasSeason && readFailed && <div role="alert" className="mb-2 text-[11px] text-amber-300" data-testid="season-profitability-read-failed">
        تعذّر تحديث بعض بيانات سجلّ الموسم. الأرقام المعروضة، إن وُجدت، من آخر قراءة ناجحة للنطاق الحالي؛ لا يمكن تأكيد غياب البيانات أو حداثتها.
      </div>}
      {!hasSeason ? (
        <div className="text-[11px]" style={{ color: T.muted }}>لا موسم نشط لعرض ربحيّته — أضِف موسماً لبدء تتبّع التكلفة.</div>
      ) : loading ? (
        <div className="text-[11px]" style={{ color: T.faint }}>جارٍ قراءة سجلّ التكاليف…</div>
      ) : disabled ? (
        <div className="text-[11px]" style={{ color: T.muted }}>سجلّ التكاليف (farm-ledger) غير مفعّل في هذه البيئة — فعِّل <span className="font-mono">FEATURE_FARM_OPERATIONS_LEDGER</span> لعرض الربحيّة الفعليّة.</div>
      ) : (
        <div className="flex flex-col gap-2">
          {/* الأرقام الأساسيّة — إيراد/تكلفة/هامش (حقيقيّة أو «—») */}
          <div className="grid grid-cols-3 gap-2">
            <Metric label="الإيراد" value={formatMoney(view.revenue, view.currency)} />
            <Metric label="التكلفة" value={view.totalCost != null ? formatMoney(view.totalCost, view.currency) : ledgerMoney(ledgerCost)} />
            <Metric
              label={view.incomplete ? 'هامش سجلّ العمليّات' : 'صافي الهامش'}
              value={formatMoney(view.grossMargin, view.currency)}
              tone={view.grossMargin == null || view.incomplete ? undefined : view.grossMargin > 0 ? '#86efac' : view.grossMargin < 0 ? '#fca5a5' : undefined}
              sub={formatPercent(view.marginPercent)}
            />
          </div>

          {notes.length > 0 && (
            <div className="flex items-start gap-1.5 text-[11px] leading-5" style={{ color: T.muted }} data-testid="season-income-notes">
              <AlertTriangle className="mt-0.5 w-3.5 h-3.5 shrink-0 text-amber-300" aria-hidden="true" />
              <div>
                {view.incomplete && <p>في دفتر المزرعة قيود لهذا الموسم لا تدخل في هذه الأرقام، فلا يُحكَم عليه بربح أو خسارة.</p>}
                {notes.map((text) => <p key={text}>{text}</p>)}
              </div>
            </div>
          )}
          {!view.available && !readFailed && (
            <div className="text-[11px]" style={{ color: T.muted }}>
              {view.reason}
              {opCount > 0 && ledgerCost != null && ledgerCurrency && !scopedProfitability?.note_ar ? ` (سُجِّلت ${opCount} عمليّة بتكلفة ${ledgerMoney(ledgerCost)} — أضِف إيراداً لحساب الربحيّة).` : ''}
            </div>
          )}

          {unboundLedger && (
            <div className="text-[11px]" style={{ color: T.muted }} data-testid="ledger-currency-unavailable">عملة تكلفة السجلّ غير مثبتة للعرض الحالي؛ لا تُعرَض المبالغ.</div>
          )}
          {coverageNote && (
            <div className="text-[11px]" style={{ color: T.muted }} data-testid="ledger-cost-coverage">{coverageNote}</div>
          )}

          {/* تفصيل التكلفة الأكبر — من السجلّ الفعليّ */}
          {ledgerCurrency && slices.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {slices.slice(0, 5).map((s) => (
                <span key={s.category} className="text-[11px] px-2 py-0.5 rounded-full" style={{ border: `1px solid ${T.line}`, color: T.ink }}>
                  <span style={{ color: T.faint }}>{catLabel(s.category)}:</span> {formatMoney(s.amount, ledgerCurrency)}
                </span>
              ))}
            </div>
          )}

          {/* أعلى انحراف مخطَّط/فعليّ + توصية الضبط */}
          {unboundVariance && (
            <div className="text-[11px]" style={{ color: T.muted }} data-testid="variance-scope-unavailable">لا يُعرَض الانحراف دون تطابق الموسم وعملة التقرير.</div>
          )}
          {partialVariance && (
            <div className="text-[11px]" style={{ color: T.muted }} data-testid="variance-cost-coverage">
              الانحرافات المعروضة جزئيّة؛ توجد عمليات بلا تكلفة مسجّلة{typeof scopedVariance?.unpriced_operations === 'number' && scopedVariance.unpriced_operations > 0 ? ` (${scopedVariance.unpriced_operations})` : ''}.
            </div>
          )}
          {scopedVariance && vars.length > 0 && (
            <div className="text-[11px] leading-5" style={{ color: T.muted }}>
              <span className="font-bold" style={{ color: T.ink }}>أبرز انحراف:</span>{' '}
              {catLabel(vars[0].category)} {vars[0].variance_amount > 0 ? '+' : ''}{formatMoney(vars[0].variance_amount, scopedVariance.currency)}
              {vars[0].variance_percent != null ? ` (${formatPercent(vars[0].variance_percent)})` : ''}
            </div>
          )}
          {topRec && (
            <div className="flex items-start gap-1.5 text-[11px] rounded-xl px-2 py-1.5" style={{ border: `1px solid ${T.line}`, color: T.muted, background: 'rgba(15,23,42,.35)' }}>
              <AlertTriangle className="w-3.5 h-3.5 shrink-0 text-amber-300" aria-hidden="true" />
              <span><span className="font-bold" style={{ color: T.ink }}>{topRec.title_ar}:</span> {topRec.message_ar}</span>
            </div>
          )}

          {/* الحالة الاقتصاديّة العميقة — كثافات وحدة حقيقيّة من economic-state */}
          {(intensities.length > 0 || eco) && (
            <div className="flex flex-wrap items-center gap-1.5" data-testid="economic-intensities">
              <Gauge className="w-3.5 h-3.5 text-sky-300" aria-hidden="true" />
              {intensities.map((i) => (
                <span key={i.label} className="text-[11px] px-2 py-0.5 rounded-full" style={{ border: `1px solid ${T.line}`, color: T.ink }}>
                  <span style={{ color: T.faint }}>{i.label}:</span> {i.value}
                </span>
              ))}
              {eco && (
                <span
                  className="text-[10px] px-2 py-0.5 rounded-full font-semibold"
                  style={{
                    border: `1px solid ${eco.budget_variance_status === 'critical' ? '#7c2d12' : T.line}`,
                    color: eco.budget_variance_status === 'critical' ? '#fca5a5' : eco.budget_variance_status === 'watch' ? '#fdba74' : T.muted,
                  }}
                >
                  الموازنة: {budgetStatusLabel(eco.budget_variance_status)}
                </span>
              )}
            </div>
          )}
          {effRec && (
            <div className="text-[11px]" style={{ color: T.muted }}>
              <span className="font-bold" style={{ color: T.ink }}>{effRec.title_ar}:</span> {effRec.message_ar}
            </div>
          )}

          {/* سعر التعادل — تكلفة السجلّ الفعليّة + غلّة متوقَّعة من المستخدم (إرشاديّ) */}
          {!breakEvenInputs && ((ledgerCost ?? 0) > 0 || (eco?.total_cost ?? 0) > 0) && (
            <div className="text-[11px]" style={{ color: T.muted }} data-testid="break-even-unavailable">
              {scopedEconomicState
                ? 'سعر التعادل غير متاح دون تكلفة موسمية مكتملة بعملة واحدة ومساحة موثّقة من سجلّ المالك.'
                : 'لم تصل بيانات تكلفة الموسم ومساحته، فلا يُحسب سعر التعادل.'}
            </div>
          )}
          {breakEvenInputs && (
            <div className="flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: T.muted }} data-testid="break-even-tool">
              <Scale className="w-3.5 h-3.5 shrink-0 text-emerald-300" aria-hidden="true" />
              <label htmlFor="be-yield" className="font-bold" style={{ color: T.ink }}>غلّة متوقَّعة (طن/هـ):</label>
              <input
                id="be-yield"
                type="number"
                min="0"
                step="0.1"
                value={yieldInput}
                onChange={(e) => setYieldInput(e.target.value)}
                placeholder="تقديرك"
                className="w-20 px-2 py-0.5 rounded-lg text-[11px]"
                style={{ border: `1px solid ${T.line}`, background: 'rgba(2,6,23,.5)', color: T.ink }}
              />
              {breakEvenQ.data?.supported && breakEvenQ.data.break_even_price_per_t != null && (
                <span style={{ color: T.ink }}>
                  سعر التعادل ~<span className="font-bold">{formatMoney(breakEvenQ.data.break_even_price_per_t, breakEvenInputs.currency)}</span>/طن
                  {breakEvenQ.data.total_yield_t != null ? ` (إنتاج ${breakEvenQ.data.total_yield_t} طن)` : ''}
                </span>
              )}
              {breakEvenQ.data && !breakEvenQ.data.supported && (
                <span style={{ color: T.faint }}>{breakEvenQ.data.message_ar ?? '—'}</span>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

function Metric({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }) {
  return (
    <div className="rounded-xl border p-2" style={{ borderColor: T.line, background: 'rgba(15,23,42,.35)' }}>
      <div className="text-[10px]" style={{ color: T.faint }}>{label}</div>
      <div className="text-sm font-bold" style={{ color: tone ?? T.ink }}>{value}</div>
      {sub && <div className="text-[10px]" style={{ color: T.faint }}>{sub}</div>}
    </div>
  );
}
