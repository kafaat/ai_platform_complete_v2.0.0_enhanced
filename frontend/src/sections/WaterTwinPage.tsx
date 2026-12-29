// ═══════════════════════════════════════════════════════════════
// SAHOOL — WaterTwinPage (توأم المياه التفاعليّ — المرحلة الثانية)
// «ماذا لو أخّرتُ الريّ N يوماً؟ خفّضتُه X٪؟» → أثر على نضوب الجذور وأيّام الإجهاد
// واستهلاك الماء (مسار FAO-56 أماميّ، مُغذّى بدفتر المياه v98 للحقل).
// صدق: لا غلّة مُلفّقة — أيّام إجهاد/استهلاك ماء فقط؛ مصدر كلّ قيمة مُعلَن (من الدفتر أم الطلب).
// ═══════════════════════════════════════════════════════════════
import { useEffect, useRef, useState } from 'react';
import { Droplets, GitCompare, Info, AlertTriangle } from 'lucide-react';
import { useSelectedField } from '../hooks/useSelectedField';
import { simulateFieldWaterTwin, asApiError } from '../services/api';
import type { FieldWaterTwinInput, WaterTwinResult } from '../services/api';
import { useLocation } from 'react-router';
import { requiredNumber, typedNumber } from '../lib/typedNumber';

export default function WaterTwinPage() {
  const location = useLocation();
  const routeFieldId = ((location.state as { fieldId?: string } | null)?.fieldId) ?? null;
  const { options, isLoading: fieldsLoading, fieldId, setFieldId } = useSelectedField({ routeFieldId });
  const [taw, setTaw] = useState('100');
  const [raw, setRaw] = useState('40');
  const [dynamicTaw, setDynamicTaw] = useState(false);
  const [soilChoice, setSoilChoice] = useState<{ fieldId: string; texture: string } | null>(null);
  const texture = soilChoice?.fieldId === fieldId ? soilChoice.texture : '';
  const [horizon, setHorizon] = useState('7');
  const [baselineIrr, setBaselineIrr] = useState('6');
  const [rain, setRain] = useState('0');
  const [etcOverride, setEtcOverride] = useState('');
  const [initOverride, setInitOverride] = useState('');
  const [kind, setKind] = useState<'delay' | 'scale'>('scale');
  const [delayDays, setDelayDays] = useState(3);
  const [scalePct, setScalePct] = useState(80);

  const contextKey = JSON.stringify([fieldId, taw, raw, dynamicTaw, texture, horizon, baselineIrr, rain, etcOverride, initOverride, kind, delayDays, scalePct]);
  const [storedResult, setStoredResult] = useState<{ key: string; data: WaterTwinResult } | null>(null);
  const result = storedResult?.key === contextKey ? storedResult.data : null;
  const requestId = useRef(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    requestId.current += 1;
    setStoredResult(null);
    setLoading(false);
    setError(null);
    return () => { requestId.current += 1; };
  }, [contextKey]);

  const onSimulate = () => {
    if (!fieldId) return;
    let payload: FieldWaterTwinInput;
    try {
      if (dynamicTaw && !texture) throw new Error('اختر قوام التربة للسيناريو قبل المحاكاة.');
      payload = {
        ...(dynamicTaw ? { texture } : {
          taw_mm: requiredNumber('TAW', taw),
          raw_mm: requiredNumber('RAW', raw),
        }),
        horizon_days: Math.max(1, Math.min(60, Math.round(requiredNumber('الأفق', horizon)))),
        baseline_irrigation_mm: requiredNumber('ريّ يوميّ أساس', baselineIrr),
        daily_rain_mm: requiredNumber('مطر يوميّ', rain),
        // الفارغ ⇒ null: الخادم يأخذهما من الدفتر، أو يقول إنّه لا يعرفهما. الصفر يعني تربةً مشبعة.
        daily_etc_mm: typedNumber('ETc يوميّ', etcOverride),
        initial_depletion_mm: typedNumber('نضوب ابتدائيّ', initOverride),
        scenario_kind: kind,
        delay_days: kind === 'delay' ? delayDays : 0,
        scale_factor: kind === 'scale' ? scalePct / 100 : 1,
      };
    } catch (e) {
      setStoredResult(null);
      setError((e as Error).message);
      return;
    }
    setLoading(true);
    setError(null);
    const activeRequest = ++requestId.current;
    simulateFieldWaterTwin(fieldId, payload)
      .then(r => { if (activeRequest === requestId.current) setStoredResult({ key: contextKey, data: r }); })
      .catch(e => {
        if (activeRequest !== requestId.current) return;
        const detail = asApiError(e)?.response?.data?.detail;
        setError(typeof detail === 'string' ? detail : 'تعذّرت المحاكاة.');
        setStoredResult(null);
      })
      .finally(() => { if (activeRequest === requestId.current) setLoading(false); });
  };

  const inputCls = 'px-3 py-2 rounded-lg text-sm w-full';
  const inputStyle = { background: 'rgb(var(--sahool-surface-2))', border: '1px solid rgb(var(--sahool-border))', color: 'rgb(var(--sahool-text))' } as const;

  return (
    <div className="space-y-5 max-w-4xl mx-auto" dir="rtl">
      <div className="flex items-center gap-2">
        <Droplets className="w-5 h-5 text-ops-info" />
        <h2 className="text-xl font-bold text-sahool-text">توأم المياه (محاكاة تفاعليّة)</h2>
      </div>
      <p className="text-sm text-sahool-muted">
        «ماذا لو أخّرتُ الريّ أيّاماً؟ خفّضتُه نسبةً؟» — يحاكي مسار نضوب منطقة الجذور للأيّام القادمة
        (FAO-56) مُغذّى بأحدث صفوف <span className="text-sahool-text">دفتر المياه</span> عند توفرها، أو بقيمة النضوب الابتدائي المدخلة هنا، ويقارن
        الأساس بالبديل. القيم <span className="text-ops-warning">تقديريّة غير معايَرة</span>، و
        <span className="text-ops-warning"> لا يُقدَّر أثر الغلّة</span> (غير مُنمذَج).
      </p>

      {/* Form */}
      <div className="rounded-xl border p-4 space-y-4" style={{ background: 'rgb(var(--sahool-surface))', borderColor: 'rgb(var(--sahool-border))' }}>
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
          <label className="flex flex-col gap-1 col-span-2 sm:col-span-3">
            <span className="text-xs text-sahool-muted">الحقل</span>
            <select value={fieldId} onChange={e => setFieldId(e.target.value)} className={inputCls} style={inputStyle}>
              <option value="">{fieldsLoading ? 'تحميل الحقول…' : 'اختر حقلاً'}</option>
              {options.map(o => <option key={o.id} value={o.id}>{o.name}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2 col-span-2 sm:col-span-3 text-sm">
            <input type="checkbox" checked={dynamicTaw} onChange={e => setDynamicTaw(e.target.checked)} />
            اشتقاق TAW/RAW من نمو الجذور (سيناريو تقديري)
          </label>
          {dynamicTaw ? (
            <div className="col-span-2 sm:col-span-3 space-y-2">
              <label className="flex flex-col gap-1">
                <span className="text-xs text-sahool-muted">قوام التربة للسيناريو</span>
                <select value={texture} onChange={e => setSoilChoice({ fieldId: fieldId || '', texture: e.target.value })} className={inputCls} style={inputStyle}>
                  <option value="">اختر القوام صراحةً</option>
                  <option value="sand">رملية</option>
                  <option value="loamy sand">رملية طميية</option>
                  <option value="sandy loam">طميية رملية</option>
                  <option value="loam">طميية</option>
                  <option value="silt loam">طميية غرينية</option>
                  <option value="silt">غرينية</option>
                  <option value="clay loam">طميية طينية</option>
                  <option value="silty clay">طينية غرينية</option>
                  <option value="clay">طينية</option>
                </select>
              </label>
              <p className="text-xs text-sahool-muted">
                يستخدم الخادم محصول الحقل وعمره، وقوام السيناريو المختار، وتقديرات FAO-56
                (حدا عمق الجذور 0.1 و1 متر، ونسبة الاستنزاف 0.5). ليست قياسات ميدانية ولا تمنح إذن الري.
              </p>
            </div>
          ) : (
            <>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">TAW (مم)</span>
            <input value={taw} onChange={e => setTaw(e.target.value)} inputMode="decimal" className={inputCls} style={inputStyle} />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">RAW (مم)</span>
            <input value={raw} onChange={e => setRaw(e.target.value)} inputMode="decimal" className={inputCls} style={inputStyle} />
          </label>
            </>
          )}
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">الأفق (يوم)</span>
            <input value={horizon} onChange={e => setHorizon(e.target.value)} inputMode="numeric" className={inputCls} style={inputStyle} />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">ريّ يوميّ أساس (مم)</span>
            <input value={baselineIrr} onChange={e => setBaselineIrr(e.target.value)} inputMode="decimal" className={inputCls} style={inputStyle} />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">مطر يوميّ (مم)</span>
            <input value={rain} onChange={e => setRain(e.target.value)} inputMode="decimal" className={inputCls} style={inputStyle} />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">ETc يوميّ (اختياريّ — وإلّا من الدفتر)</span>
            <input value={etcOverride} onChange={e => setEtcOverride(e.target.value)} inputMode="decimal" placeholder="من الدفتر" className={inputCls} style={inputStyle} />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">نضوب ابتدائيّ (اختياريّ — وإلّا من الدفتر)</span>
            <input value={initOverride} onChange={e => setInitOverride(e.target.value)} inputMode="decimal" placeholder="من الدفتر" className={inputCls} style={inputStyle} />
          </label>
        </div>

        {/* Scenario sliders */}
        <div className="rounded-lg border p-3 space-y-3" style={{ borderColor: '#334155', background: '#0f1117' }}>
          <div className="flex items-center gap-4 text-sm">
            <span className="text-slate-400">البديل:</span>
            <label className="flex items-center gap-1.5 cursor-pointer">
              <input type="radio" checked={kind === 'scale'} onChange={() => setKind('scale')} />
              <span className="text-slate-200">تخفيض الريّ</span>
            </label>
            <label className="flex items-center gap-1.5 cursor-pointer">
              <input type="radio" checked={kind === 'delay'} onChange={() => setKind('delay')} />
              <span className="text-slate-200">تأجيل الريّ</span>
            </label>
          </div>
          {kind === 'scale' ? (
            <label className="flex flex-col gap-1">
              <span className="text-xs text-slate-400">عمق الريّ في البديل: {scalePct}٪ من الأساس</span>
              <input type="range" min={0} max={100} step={5} value={scalePct}
                onChange={e => setScalePct(Number(e.target.value))} className="w-full" />
            </label>
          ) : (
            <label className="flex flex-col gap-1">
              <span className="text-xs text-slate-400">تأجيل الريّ: {delayDays} يوم</span>
              <input type="range" min={0} max={14} step={1} value={delayDays}
                onChange={e => setDelayDays(Number(e.target.value))} className="w-full" />
            </label>
          )}
        </div>

        <button onClick={onSimulate} disabled={!fieldId || loading}
          className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-medium text-white disabled:opacity-50"
          style={{ background: loading ? '#0369a1' : '#0ea5e9' }}>
          <GitCompare className="w-4 h-4" /> {loading ? 'محاكاة…' : 'حاكِ السيناريو'}
        </button>
        {!fieldId && <p className="text-xs text-sahool-muted">اختر حقلاً أوّلاً.</p>}
      </div>

      {error && (
        <div role="alert" className="rounded-lg border p-3 flex items-start gap-2 text-sm"
          style={{ background: '#3f1d1d', borderColor: '#7f1d1d', color: '#fecaca' }}>
          <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" /> <span>{error}</span>
        </div>
      )}

      {result && (
        <div className="space-y-4">
          {/* مصدر التغذية (شفافيّة) */}
          <div className="rounded-lg border p-3 text-xs text-sahool-muted flex items-start gap-2"
            style={{ background: 'rgb(var(--sahool-surface))', borderColor: 'rgb(var(--sahool-border))' }}>
            <Info className="w-4 h-4 mt-0.5 shrink-0 text-ops-info" />
            <span>
              النضوب الابتدائيّ {result.seed.initial_depletion_mm} مم
              (مصدر: <code className="text-sahool-text">{result.seed.initial_depletion_source}</code>) ·
              ETc يوميّ {result.seed.daily_etc_mm} مم
              (مصدر: <code className="text-sahool-text">{result.seed.daily_etc_source}</code>) ·
              صفوف دفتر مستخدَمة: {result.seed.ledger_rows_used}
              {result.taw_source && (
                <span className="block mt-1">
                  TAW: {result.taw_mm} مم · RAW: {result.raw_mm} مم · المصدر: <code>{result.taw_source}</code>
                  {result.root_depth_m != null && <> · عمق جذور تقديري: {result.root_depth_m} م</>}
                  {result.taw_notes?.map(note => <span key={note} className="block">{note}</span>)}
                </span>
              )}
            </span>
          </div>

          <p className="text-sm text-sahool-text">{result.summary_ar}</p>

          {/* جدول المقارنة */}
          <div className="rounded-xl border overflow-hidden" style={{ borderColor: 'rgb(var(--sahool-border))' }}>
            <table className="w-full text-sm">
              <thead>
                <tr style={{ background: '#0f1117' }}>
                  <th className="text-right px-3 py-2 text-slate-400 font-medium">المؤشّر</th>
                  <th className="text-center px-3 py-2 text-slate-400 font-medium">الأساس</th>
                  <th className="text-center px-3 py-2 text-slate-400 font-medium">البديل</th>
                  <th className="text-center px-3 py-2 text-slate-400 font-medium">الفرق</th>
                </tr>
              </thead>
              <tbody>
                {result.comparisons.map((c, i) => (
                  <tr key={i} style={{ background: i % 2 ? '#1e293b' : '#172033' }}>
                    <td className="px-3 py-2 text-slate-200">{c.metric_ar}</td>
                    <td className="px-3 py-2 text-center text-slate-300">{c.baseline} {c.unit}</td>
                    <td className="px-3 py-2 text-center text-slate-300">{c.scenario} {c.unit}</td>
                    <td className="px-3 py-2 text-center font-medium"
                      style={{ color: c.delta > 0 ? '#fca5a5' : c.delta < 0 ? '#86efac' : '#94a3b8' }}>
                      {c.delta > 0 ? '+' : ''}{c.delta} {c.unit}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* مسار النضوب اليوميّ */}
          <div className="rounded-xl border overflow-x-auto" style={{ borderColor: 'rgb(var(--sahool-border))' }}>
            <table className="w-full text-xs">
              <thead>
                <tr style={{ background: '#0f1117' }}>
                  <th className="px-2 py-2 text-slate-400 font-medium">يوم</th>
                  <th className="px-2 py-2 text-slate-400 font-medium">نضوب الأساس (مم)</th>
                  <th className="px-2 py-2 text-slate-400 font-medium">نضوب البديل (مم)</th>
                  <th className="px-2 py-2 text-slate-400 font-medium">إجهاد البديل؟</th>
                </tr>
              </thead>
              <tbody>
                {result.scenario.states.map((s, i) => {
                  const b = result.baseline.states[i];
                  return (
                    <tr key={s.day} style={{ background: i % 2 ? '#1e293b' : '#172033' }}>
                      <td className="px-2 py-1.5 text-center text-slate-300">{s.day}</td>
                      <td className="px-2 py-1.5 text-center text-slate-300">{b ? b.depletion_mm : '—'}</td>
                      <td className="px-2 py-1.5 text-center text-slate-300">{s.depletion_mm}</td>
                      <td className="px-2 py-1.5 text-center">
                        {s.stressed
                          ? <span className="text-orange-300">إجهاد</span>
                          : <span className="text-emerald-400">سليم</span>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
