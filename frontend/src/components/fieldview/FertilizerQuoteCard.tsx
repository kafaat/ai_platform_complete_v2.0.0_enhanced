import { useRef, useState } from 'react';
import { useCostCategories } from '../../hooks/useManagerConsole';
import { getAuthScope } from '../../lib/authStorage';
import { acceptedFertilizerEstimate, sameFertilizerEvidence, matchesFertilizerQuoteTotals, type DistrictCalibration, type FertilizerEstimate, type FertilizerScenarioInput, type FertilizerScenarioResponse } from '../../lib/fertilizerScenario';
import { kongApi } from '../../services/api/client';
import { fmtNum } from '../../lib/waterFieldOps';

type Quote = Omit<FertilizerScenarioResponse, 'inputs'> & {
  scope?: string;
  quantity_basis?: string;
  inputs?: { planning: FertilizerScenarioInput; area_ha: number; unit_price_per_kg: number; currency: string; quote_ref: string };
  currency?: string;
  quote_verified?: boolean;
  included_in_feasibility?: boolean;
  included_in_lifecycle?: boolean;
  product_kg?: number;
  quoted_cost?: number;
  source_digest?: string;
  source_digest_scope?: string;
};

// Only the explicit server result is displayed, not a client-side estimate.
type DisplayQuote = { product_kg: number; quoted_cost: number; currency: string; source_digest: string };
const fields = [
  ['area', 'المساحة المفترضة (هكتار)'],
  ['unitPrice', 'سعر شراء كيلو السماد'],
  ['cropPrice', 'سعر بيع طن المحصول (لعقد الجدوى فقط)'],
  ['currency', 'عملة عرض السعر (رمز من ثلاثة أحرف)'],
  ['reference', 'مرجع عرض سعر السماد'],
] as const;
type Form = Record<typeof fields[number][0], string>;

export default function FertilizerQuoteCard({ planning, estimate, calibration, authScope }: { planning: FertilizerScenarioInput; estimate: FertilizerEstimate; calibration?: DistrictCalibration; authScope: string }) {
  const capabilities = useCostCategories(Boolean(authScope), 0);
  const [form, setForm] = useState<Form>({ area: '', unitPrice: '', cropPrice: '', currency: '', reference: '' });
  const [result, setResult] = useState<DisplayQuote | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const revision = useRef(0);
  function invalidate() {
    revision.current += 1;
    setResult(null);
    setError('');
    setBusy(false);
  }

  async function calculate() {
    invalidate();
    const id = revision.current;
    if (!authScope || getAuthScope() !== authScope) return;
    const area = Number(form.area), unitPrice = Number(form.unitPrice), cropPrice = Number(form.cropPrice);
    const currency = form.currency.trim(), quote_ref = form.reference.trim();
    if (![form.area, form.unitPrice, form.cropPrice].every(s => s.trim() !== '') ||
        ![area, unitPrice, cropPrice].every(Number.isFinite) || area <= 0 || unitPrice < 0 || cropPrice < 0 ||
        !/^[A-Z]{3}$/.test(currency) || !quote_ref || quote_ref.length > 500 ||
        !Number.isFinite(area * planning.target_yield_t_ha * cropPrice)) {
      setError('أدخل المساحة والأسعار والعملة ومرجع العرض صراحةً.');
      return;
    }
    setBusy(true);
    try {
      const { data } = await kongApi.post('/api/v1/economics/feasibility', {
        area_ha: area, yield_t_per_ha: planning.target_yield_t_ha, price_per_t: cropPrice,
        fertilizer_cost_scenario: { planning, currency, unit_price_per_kg: unitPrice, quote_ref },
      }, { expectedAuthScope: authScope });
      if (id !== revision.current || getAuthScope() !== authScope) return;
      const q = data?.fertilizer_cost_scenario as Quote | undefined;
      if (!q || q.status !== 'estimated' || q.scope !== 'one_commercial_fertilizer_product' ||
          q.quantity_basis !== 'rounded_4r_product_kg_ha_times_caller_area' ||
          q.quote_verified !== false || q.included_in_feasibility !== false || q.included_in_lifecycle !== false ||
          q.currency !== currency || q.inputs?.area_ha !== area || q.inputs?.unit_price_per_kg !== unitPrice ||
          q.inputs?.currency !== currency || q.inputs?.quote_ref !== quote_ref ||
          !sameFertilizerEvidence(acceptedFertilizerEstimate({ ...q, inputs: q.inputs?.planning }, planning), estimate) ||
          !sameFertilizerEvidence(q.district_calibration, calibration) ||
          (planning.district != null && q.source_digest_scope !== 'inputs_and_district_calibration') ||
          typeof q.product_kg !== 'number' || typeof q.quoted_cost !== 'number' ||
          !matchesFertilizerQuoteTotals(estimate, area, unitPrice, q.product_kg, q.quoted_cost) ||
          typeof q.source_digest !== 'string' || !/^[a-f0-9]{64}$/.test(q.source_digest)) {
        setError('لم يرجع الخادم عرض سعر مطابقًا للمدخلات وحدود الاعتماد.');
        return;
      }
      setResult({ product_kg: q.product_kg, quoted_cost: q.quoted_cost, currency, source_digest: q.source_digest });
    } catch {
      if (id === revision.current && getAuthScope() === authScope) setError('تعذر تقييم عرض السماد على الخادم.');
    } finally {
      if (id === revision.current && getAuthScope() === authScope) setBusy(false);
    }
  }

  if (!authScope || capabilities.isFetching || capabilities.isError ||
      capabilities.data?.supports_fertilizer_cost_scenario !== true) return null;
  return (
    <section aria-label="عرض تكلفة السماد" className="flex flex-col gap-2">
      <b>عرض شراء السماد التجاري</b>
      <p className="text-xs">تقدير منفصل لمنتج واحد؛ لا يُضاف إلى الربحية أو سجل التكلفة أو دورة حياة الطاقة، ولا يُعد وصفة معتمدة. مساحة المحاكاة ليست مساحة حقل موثقة.</p>
      {fields.map(([key, label]) => <label key={key}>{label}
        <input type={key === 'currency' || key === 'reference' ? 'text' : 'number'}
          step="any" value={form[key]} onChange={e => { invalidate(); setForm(v => ({ ...v, [key]: e.target.value })); }} />
      </label>)}
      <button type="button" disabled={busy} onClick={() => void calculate()}>احسب تكلفة السماد على الخادم</button>
      {error && <p role="alert">{error}</p>}
      {result && <dl aria-label="عرض سعر الخادم">
        <dt>كمية المنتج (كغ)</dt><dd>{fmtNum(result.product_kg, 2)}</dd>
        <dt>تكلفة الشراء ({result.currency})</dt><dd>{fmtNum(result.quoted_cost, 2)}</dd>
        <dt>بصمة المدخلات</dt><dd className="break-all">{result.source_digest}</dd>
      </dl>}
    </section>
  );
}
