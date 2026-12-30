import { ConnectorPanel } from './ConnectorPanel';
import { useState } from 'react';
import { western } from '../lib/sessionRequests';
import { effectiveMode, type Change, type Component, type Definition, type Measurements, type Mode, type Reading, type Values } from '../services/api/fieldMeasurements';

const input = 'mt-1 block w-full min-w-0 rounded-lg border border-slate-600 bg-slate-950 p-2 text-sm text-slate-100';
const button = 'rounded-lg bg-emerald-700 px-4 py-2 font-semibold text-white disabled:opacity-50';
const card = 'space-y-3 rounded-xl border border-slate-700 bg-slate-900/60 p-4';
const modes = {auto: 'آلي مع بديل يدوي معتمد', manual: 'يدوي معتمد فقط', disabled: 'معطّل'};
const sources = {auto: 'قراءة آلية', manual: 'قراءة يدوية معتمدة', derived: 'محسوب'};
const statusText = {
  available: 'متاح', disabled: 'معطّل', missing: 'لا توجد قراءة', invalid: 'قراءة غير صالحة',
  stale: 'انتهت صلاحية القراءة', unavailable: 'تعذّر جلب القراءة', unsupported: 'لا يوجد ربط آلي لهذا القياس. يُعتمد على إدخال يدوي موثّق بعد المراجعة.',
};
type Save = (change: Change) => void;

function elapsedWindow(seconds: number) {
  return seconds % 86400 === 0 ? `${seconds / 86400} يوم` : `${seconds / 3600} ساعة`;
}

function limits(c: Component) {
  return [c.kind === 'integer' && 'عدد صحيح',
    c.min != null && `${c.exclusive_min ? 'أكبر من' : 'من'} ${c.min}`,
    c.max != null && `حتى ${c.max}`].filter(Boolean).join(' · ');
}

function parse(c: Component, value: string) {
  if (c.kind === 'choice') return c.choices?.find(o => o.value === value)?.value;
  const digits = western(value).replace(/−/g, '-');
  if (!/^-?(?:\d+(?:\.\d+)?|\.\d+)$/.test(digits)) return;
  const n = Number(digits);
  if (!Number.isFinite(n) || Math.abs(n) > Number.MAX_SAFE_INTEGER || (c.kind === 'integer' && !Number.isSafeInteger(n)) ||
      (c.min != null && (c.exclusive_min ? n <= c.min : n < c.min)) ||
      (c.max != null && n > c.max)) return;
  return n;
}

function SensorInput({def, save}: {def: Definition; save: Save}) {
  const [raw, setRaw] = useState<Record<string, string>>({});
  const [reference, setReference] = useState('');
  const [time, setTime] = useState('');
  const [error, setError] = useState('');
  function submit() {
    const observed = Date.parse(time);
    const now = Date.now();
    if (!Number.isFinite(observed) || observed > now || now - observed > def.max_age_seconds * 1000) {
      setError('تحقّق من وقت القياس. يلزم وقت سابق ضمن مدة الصلاحية المحددة.');
      return;
    }
    const values: Values = {};
    for (const c of def.components) {
      const v = parse(c, raw[c.key] ?? '');
      if (v == null) {
        setError(`تحقّق من قيمة «${c.label_ar}» ووحدتها وحدودها.`);
        return;
      }
      values[c.key] = v;
    }
    if (def.code === 'C1' && values.min > values.max) {
      setError('الحرارة الصغرى يجب ألّا تتجاوز العظمى.');
      return;
    }
    if (def.code === 'G2' && values.wet_kg < values.dry_kg) {
      setError('الوزن بعد التجفيف يجب ألّا يتجاوز الوزن الرطب.');
      return;
    }
    const evidence = reference.trim();
    if (!/^[\p{L}\p{N} ./@:#+_-]+$/u.test(evidence) || !/[\p{L}\p{N}]/u.test(evidence)) {
      setError('اكتب مرجعاً يتضمن حروفاً أو أرقاماً دون بيانات دخول أو روابط موقّعة.');
      return;
    }
    save({action: 'submit', observed_at: new Date(observed).toISOString(), values, evidence_ref: evidence});
  }
  return (
    <form className={card} aria-label="إدخال يدوي" onChange={() => setError('')}
      onSubmit={e => { e.preventDefault(); submit(); }}>
      <h4 className="font-bold">إدخال قراءة يدوية</h4>
      <p>انقل القيم من الأداة أو السجلّ بوحداتها المحددة. تبقى القراءة معلّقة حتى يراجعها شخص آخر مؤهّل.</p>
      <div className="grid gap-3 md:grid-cols-2">
        {def.components.map(c => (
          <label key={c.key} className="min-w-0">{c.label_ar} {c.kind !== 'choice' && c.unit && c.unit !== '-' && <bdi>({c.unit})</bdi>}
            {c.kind === 'choice' ?
              <select required className={input} value={raw[c.key] ?? ''} aria-label={c.label_ar}
                onChange={e => setRaw({...raw, [c.key]: e.target.value})}>
                <option value="">اختر قيمة</option>
                {c.choices?.map(o => <option key={o.value} value={o.value}>{o.label_ar}</option>)}
              </select> :
              <>
                <input required className={input} dir="ltr" aria-label={c.label_ar} value={raw[c.key] ?? ''}
                  inputMode={c.min == null || c.min < 0 ? 'text' : 'decimal'}
                  onChange={e => setRaw({...raw, [c.key]: e.target.value})}/>
                <span className="text-xs text-slate-300">{limits(c)}</span>
              </>}
          </label>
        ))}
        <label className="min-w-0">وقت القياس بتوقيت جهازك
          <input required type="datetime-local" className={input} value={time} onChange={e => setTime(e.target.value)}/>
        </label>
        <label>مرجع القياس أو رقم السجل
          <input required className={input} dir="auto" maxLength={160}
            value={reference} onChange={e => setReference(e.target.value)}/>
        </label>
      </div>
      {error && <p role="alert" className="text-amber-200">{error}</p>}
      <button type="submit" className={button}>إرسال للمراجعة</button>
    </form>
  );
}

function ReadingValues({def, values, at}: {def: Definition; values: Values; at: string}) {
  return <>
    <ul className="flex flex-wrap gap-2">
      {Object.entries(values).map(([key, value]) => {
        const c = def.components.find(column => column.key === key);
        const label = key === 'moisture_pct' ? 'الرطوبة المحسوبة' : c?.label_ar ?? def.name_ar;
        const unit = key === 'moisture_pct' ? '%' : c?.unit ?? def.unit;
        const option = c?.choices?.find(o => o.value === value);
        return <li key={key} className="rounded-md bg-slate-950 px-2 py-1">
          {label} · <bdi className="font-semibold">{option?.label_ar ?? value} {option || unit === '-' ? '' : unit}</bdi>
        </li>;
      })}
    </ul>
    <p>وقت القياس <time dateTime={at}>{new Date(at).toLocaleString('ar')}</time></p>
  </>;
}

function ReviewForm({reading, save}: {reading: Reading; save: Save}) {
  const [note, setNote] = useState('');
  const [decision, setDecision] = useState('');
  return <form className="space-y-3" aria-label="مراجعة مستقلة" onSubmit={e => {
    e.preventDefault();
    if (note.trim().length >= 3 && (decision === 'approved' || decision === 'rejected')) {
      save({action: 'review', reading_id: reading.id, decision, review_note: note.trim()});
    }
  }}>
    <label className="block">سبب قرار المراجعة
      <input type="text" required minLength={3} maxLength={500} className={input} value={note}
        onChange={e => setNote(e.target.value)}/>
    </label>
    <label className="block">القرار بعد التحقق من المرجع والقيم والوحدات
      <select required className={input} value={decision} onChange={e => setDecision(e.target.value)}>
        <option value="">اختر القرار</option>
        <option value="approved">اعتماد القراءة</option>
        <option value="rejected">رفض القراءة</option>
      </select>
    </label>
    <button type="submit" disabled={!decision || note.trim().length < 3} className={button}>تأكيد قرار المراجعة</button>
  </form>;
}

function Setting({mode, derived, automatic, save}: {mode: Mode; derived: boolean; automatic: boolean; save: Save}) {
  const allowed: Mode[] = derived ? ['auto', 'disabled'] : automatic ? ['auto', 'manual', 'disabled'] : ['manual', 'disabled'];
  const [next, setNext] = useState(mode);
  return <form className="flex flex-wrap items-end gap-3" onSubmit={e => {
    e.preventDefault();
    if (mode !== next && allowed.includes(next)) save({action: 'configure', mode: next});
  }}>
    <label className="min-w-0 flex-1">طريقة الحصول على القياس
      <select value={next} className={input} onChange={e => setNext(e.target.value as Mode)}>
        {allowed.map(value => <option key={value} value={value}>
          {derived && value === 'auto' ? 'حساب آلي' : modes[value]}
        </option>)}
      </select>
    </label>
    <button className={button} disabled={mode === next} type="submit">حفظ الإعداد</button>
  </form>;
}

export function MeasurementDetail({data, def, save, select}: {
  data: Measurements; def: Definition; save: Save; select: (code: string) => void;
}) {
  const fact = data.facts[def.code];
  const stored = data.stored[def.code];
  const mode = effectiveMode(def, fact);
  const pending = stored?.pending;
  const latest = stored?.latest;
  const reviewing = data.can_review && data.reviewable_codes.includes(def.code) && pending?.submitted_by.trim().toLowerCase() !== data.actor_id.trim().toLowerCase();
  const parent = data.catalog.find(c => c.code === def.derived_from);
  return <div className="space-y-3">
    <section className={card}>
      <h3 className="text-base font-semibold text-emerald-200">{def.name_ar} · <bdi>{def.code}</bdi></h3>
      <p>المصدر المتوقع · {def.source} {def.ground_truth !== '-' && <> · مرجع التحقق · {def.ground_truth}</>}</p>
      <p>صلاحية القياس · {elapsedWindow(def.max_age_seconds)}</p>
      {def.note && def.usage === 'field' && <p>{def.note}</p>}
      {def.guidance_ar && <p>{def.guidance_ar}</p>}
      {def.usage === 'spatial_prior' && <p>حدّد إحداثيات داخل حدود الحقل المرسومة. يلزم رسم الحقل أولاً.</p>}
      <p>الإعداد الحالي · {def.derived_from && mode === 'auto' ? 'حساب آلي' : modes[mode]}</p>
      {!def.derived_from && <p>المصدر الآلي · {statusText[fact.automatic_supported ? fact.automatic_status : 'unsupported']}</p>}
      {fact.status === 'available' && fact.source && fact.values && fact.observed_at ? <>
        <p className="font-semibold text-emerald-200">{sources[fact.source]}</p>
        <ReadingValues def={def} values={fact.values} at={fact.observed_at}/>
        {fact.source_ref && <p className="break-all">المرجع · <bdi>{fact.source_ref}</bdi></p>}
      </> : <p className="text-amber-200">حالة القياس · {statusText[fact.status]}</p>}
      {parent && <button type="button" className="text-emerald-200 underline" onClick={() => select(parent.code)}>
        انتقل إلى المدخل · {parent.name_ar} <bdi>{parent.code}</bdi>
      </button>}
      {data.can_configure && <Setting mode={mode} derived={!!def.derived_from} automatic={fact.automatic_supported} save={save}/>}
      {!def.derived_from && mode === 'auto' &&
        <p className="text-slate-300">للقياس الآلي الصالح الأولوية. عند غيابه يُستخدم البديل اليدوي المعتمد الساري.</p>}
    </section>
    <ConnectorPanel data={data} def={def} save={save}/>
    {pending && <section className={card}>
      <h4 className="font-bold text-amber-200">قراءة يدوية بانتظار المراجعة</h4>
      <ReadingValues def={def} values={pending.values} at={pending.observed_at}/>
      <p className="break-all">المرجع · <bdi>{pending.evidence_ref}</bdi> · المُدخل · <bdi>{pending.submitted_by}</bdi></p>
      {reviewing ? <ReviewForm reading={pending} save={save}/> :
        <p>تتطلب القراءة مراجعة شخص آخر مخوّل بهذا القياس.</p>}
    </section>}
    {latest && latest.status !== 'pending' && <details className={card}>
      <summary className="cursor-pointer">آخر قراءة يدوية · {latest.status === 'rejected' ? 'مرفوضة' : 'معتمدة'}</summary>
      <ReadingValues def={def} values={latest.values} at={latest.observed_at}/>
      <p className="break-all">المرجع · <bdi>{latest.evidence_ref}</bdi> · المراجع · <bdi>{latest.reviewed_by}</bdi></p>
      {latest.review_note && <p>{latest.review_note}</p>}
    </details>}
    {data.can_submit && mode !== 'disabled' && !def.derived_from && !pending &&
      <SensorInput def={def} save={save}/>}
  </div>;
}
