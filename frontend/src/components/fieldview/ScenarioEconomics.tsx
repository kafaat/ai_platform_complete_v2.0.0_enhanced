import { useEffect, useRef, useState } from 'react';
import {
  buildEconomics, compareEconomics, economicInputs, inputKeys,
  type Comparison, type EconomicDraft, type InputKey, type YieldUnit,
} from '../../services/api/scenarioEconomics';

const box = 'rounded border border-slate-700 bg-slate-950 p-1.5 text-slate-100';
const label = (index: number) => index === 0 ? 'الأساس' : `البديل ${index}`;

function ComparisonRows({ result }: { result: Comparison }) {
  return <div className="mt-3 grid gap-2" aria-live="polite">
    <p>القيم لكل هكتار بعملة {result.currency}</p>
    {[result.baseline, ...result.alternatives].map((row, i) => {
      const alternative = i > 0 ? result.alternatives[i - 1] : null;
      const comparable = result.baseline.status === 'evaluated' && row.status === 'evaluated'
        && alternative?.comparable && alternative.margin_delta != null;
      const state = row.state;
      return <section key={i} aria-label={`نتيجة ${label(i)}`} className="rounded-lg border border-slate-700 p-2">
        <h4 className="font-semibold text-emerald-200">{label(i)}
          {comparable && alternative?.scenario_id === result.best_comparable_scenario_id && ' · الأعلى بين البدائل القابلة للمقارنة'}
        </h4>
        {row.status !== 'evaluated' || !state ? <p>لم يُقيّم. المدخلات الناقصة {row.limitations.map(
          reason => economicInputs[reason.replace(/_missing$/, '') as InputKey] ?? reason).join('، ')}</p>
          : <>
            <p>الإيراد {state.gross_revenue} · الماء {state.water_cost} · الطاقة {state.energy_cost} · السماد {state.fertilizer_cost}</p>
            <p>مجموع التكاليف {state.total_cost} · الهامش {state.expected_margin} · العائد {row.roi_pct == null ? 'غير معرّف' : row.roi_pct + '%'}</p>
            {alternative && <p>{comparable ? `فرق الهامش عن الأساس ${alternative.margin_delta}` : 'تعذرت المقارنة بالأساس'}</p>}
          </>}
      </section>;
    })}
  </div>;
}

export default function ScenarioEconomics() {
  const [rows, setRows] = useState<EconomicDraft[]>([{}, {}]);
  const [currency, setCurrency] = useState('');
  const [unit, setUnit] = useState<YieldUnit>('t');
  const [result, setResult] = useState<Comparison>();
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const current = useRef<AbortController | null>(null);
  useEffect(() => () => current.current?.abort(), []);
  const reset = () => { setResult(undefined); setError(''); };
  async function run() {
    reset();
    let request;
    try { request = buildEconomics(rows, currency, unit); }
    catch (e) { setError((e as Error).message); return; }
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    setPending(true);
    try {
      const data = await compareEconomics(request, controller.signal);
      if (!controller.signal.aborted) setResult(data);
    } catch {
      if (!controller.signal.aborted) setError('تعذّر إتمام المقارنة. راجع المدخلات وأعد المحاولة.');
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }
  const mass = unit === 'kg' ? 'كغ' : 'طن';
  return <div className="text-xs text-slate-200" dir="rtl">
    <p className="mb-2">مقارنة افتراضية لكل هكتار. لا تُسجّل تكاليف ولا تُنفّذ عمليات. اترك المجهول فارغاً وأدخل الصفر صراحةً.</p>
    <fieldset disabled={pending} className="min-w-0 space-y-2">
      <div className="flex flex-wrap gap-3">
        <label>رمز العملة <input className={box + ' w-24'} placeholder="YER" value={currency}
          onChange={e => { reset(); setCurrency(e.target.value); }} /></label>
        <label>وحدة الإنتاج <select className={box} value={unit} onChange={e => {
          reset();
          setUnit(e.target.value as YieldUnit);
          setRows(rows.map(row => ({ ...row, expected_yield_t_ha: '', crop_price_per_t: '' })));
        }}>
          <option value="t">طن</option><option value="kg">كغ</option>
        </select></label>
        <span>تغيير الوحدة يمسح كمية المحصول وسعره فقط.</span>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-right">
          <thead><tr><th>البند</th>{rows.map((_, index) => <th key={index}>{label(index)}</th>)}</tr></thead>
          <tbody>{inputKeys.map(key => <tr key={key}>
            <th className="whitespace-nowrap pl-2 font-normal">{economicInputs[key]}
              {key === 'expected_yield_t_ha' && ` (${mass}/هـ)`}
              {key === 'crop_price_per_t' && ` (لكل ${mass})`}
            </th>
            {rows.map((row, index) => <td key={index} className="p-1">
              <input type="text" inputMode="decimal" dir="ltr" className={box + ' w-24'}
                aria-label={label(index) + ' ' + economicInputs[key]} value={row[key] ?? ''}
                onChange={e => {
                  reset();
                  setRows(rows.map((r, i) => i === index ? { ...r, [key]: e.target.value } : r));
                }} />
            </td>)}
          </tr>)}</tbody>
        </table>
      </div>
      <div className="flex flex-wrap gap-3">
        {rows.length < 21 && <button type="button" onClick={() => { reset(); setRows([...rows, {}]); }}>إضافة بديل</button>}
        {rows.length > 2 && <button type="button" onClick={() => { reset(); setRows(rows.slice(0, -1)); }}>إزالة البديل الأخير</button>}
        <button type="button" className="rounded-lg bg-emerald-700 px-3 py-2 text-white" onClick={() => void run()}>
          {pending ? 'جارٍ الحساب…' : 'قارن اقتصادياً'}
        </button>
      </div>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    {result && <ComparisonRows result={result} />}
  </div>;
}
