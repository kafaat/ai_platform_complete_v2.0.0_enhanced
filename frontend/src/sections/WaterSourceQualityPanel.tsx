import { useRef, useState } from 'react';
import {
  waterAttempt, writeSourceSample, type Attempt, type FieldSources, type SourceSample,
} from '../services/api/waterSources';

const reasons: Record<string, string> = {
  WATER_SALINITY_LIMIT_EXCEEDED: 'تجاوزت الملوحة الحد المعتمد',
  WATER_QUALITY_REQUIRED: 'لم تسجّل عينة للمصدر',
  WATER_QUALITY_STALE: 'انتهت صلاحية العينة',
  WATER_QUALITY_EC_REQUIRED: 'ينقص قياس التوصيل',
  WATER_QUALITY_TIMESTAMP_INVALID: 'وقت العينة غير صالح',
  WATER_QUALITY_NOT_DECISION_GRADE: 'العينة غير معتمدة للقرار',
  WATER_QUALITY_HAZARD_PENDING_APPROVAL: 'نتيجة خطرة بانتظار الاعتماد الثاني',
  WATER_QUALITY_UNVALIDATED_HAZARD: 'نتيجة خطرة لم تتحقق بعد',
  WATER_QUALITY_LATE_RESULT_UNRECONCILED: 'نتيجة متأخرة تستلزم مراجعة',
  result_outside_approved_limits: 'خارج الحدود المعتمدة',
  lifts_salinity_block: 'قد ترفع حجب الملوحة',
  corrects_approved_result: 'تصحيح نتيجة معتمدة',
};
const units: Record<string, string> = {
  ec_ds_m: 'EC (dS/m)', ph: 'pH', sar: 'SAR', sodium_meq_l: 'Na (meq/L)',
  calcium_meq_l: 'Ca (meq/L)', magnesium_meq_l: 'Mg (meq/L)',
  chloride_mg_l: 'Cl (mg/L)', boron_mg_l: 'B (mg/L)',
};
const describe = (code: string) => reasons[code] ?? code;

export default function WaterSourceQualityPanel({ view, scope, busy, setBusy, refresh }: {
  view: FieldSources; scope: string; busy: boolean;
  setBusy: (v: boolean) => void; refresh: (message: string) => Promise<void>;
}) {
  const [source, select] = useState('');
  const [quality, grade] = useState('measured');
  const [error, report] = useState('');
  const attempt = useRef<Attempt | null>(null);
  const active = view.sources.filter(s => s.selectable && view.assignments.some(a => a.source_id === s.source_id));
  const available = (id: string) => active.some(s => s.source_id === id);
  async function send(id: string, payload: SourceSample, form?: HTMLFormElement) {
    if (busy || !available(id)) return;
    setBusy(true);
    report('');
    try {
      const key = waterAttempt(attempt, [view.field_id, view.revision, id, payload]);
      const receipt = await writeSourceSample(view, id, scope, payload, key);
      if (attempt.current?.key !== key) return;
      attempt.current = null;
      if (form) {
        form.reset();
        select('');
        grade('measured');
      }
      const status = receipt.pending_second_approval ? 'بانتظار مختص آخر' :
        receipt.decision_grade ? 'عينة معتمدة للقرار' : 'قياس غير معتمد للقرار';
      await refresh('إيصال العينة ' + receipt.sample_id + ' · ' + status);
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      const code = typeof detail === 'string' ? detail : (detail as { error?: unknown })?.error;
      const refusals: Record<string, string> = {
        water_quality_sar_contradicts_ions: 'قيمة SAR تتعارض مع الأيونات المقيسة.',
        water_quality_sar_undefined_for_ions: 'تعذّر حساب SAR من هذه الأيونات.',
        water_quality_sampled_in_future: 'وقت العينة في المستقبل.',
        water_quality_sampled_at_implausible: 'تاريخ العينة أقدم من الفترة المقبولة.',
        water_quality_decision_grade_needs_laboratory_report: 'يلزم اسم المختبر ومرجع التقرير للاعتماد.',
        water_quality_second_approver_must_differ: 'يجب أن يعتمد العينة مختص آخر.',
        source_assignment_changed: 'تغيّر ربط المصدر بالحقل. أعد القراءة.',
      };
      report(typeof code === 'string' && Object.prototype.hasOwnProperty.call(refusals, code) ? refusals[code] + ' · ' + code :
        'تعذّر تأكيد العينة. تحقق من الصلاحيات وبيانات المختبر ووقت القياس وتوافق SAR مع الأيونات، ثم أعد القراءة.');
      setBusy(false);
    }
  }
  return <section className="space-y-3" aria-label="جودة المصادر المرتبطة">
    <h3>دليل الملوحة في التوصية</h3>
    <p>تُراجع جميع المصادر. اعتماد عينة لا يمنح إذن التشغيل.</p>
    {view.salinity_blocker && <p className="text-amber-400">تعذّر اجتياز فحص الملوحة · {view.salinity_blocker}</p>}
    {view.verdicts?.map(v => <article key={v.water_source_id} className="rounded border p-2">
      <b>{view.sources.find(s => s.source_id === v.water_source_id)?.name}</b>
      <p>EC ‏{v.water_ec_ds_m ?? '—'} · الحد {v.maximum_allowed_ec_ds_m ?? '—'} dS/m</p>
      {v.water_quality_sample_id && <p>العينة المستخدمة {v.water_quality_sample_id}
        {v.sampled_at && ' · ' + new Date(v.sampled_at).toLocaleString('ar')}</p>}
      <p>{v.status === 'clear' ? 'اجتاز هذا المصدر فحص الملوحة' :
        v.blocking_reasons.map(describe).join('، ') || 'تعذّر إثبات الجودة'}</p>
    </article>)}
    {error && <p role="alert">{error}</p>}
    {view.can_approve && view.pending?.map(p => <article key={p.sample_id} className="space-y-2 rounded border p-3">
      <b>مراجعة عينة {view.sources.find(s => s.source_id === p.source_id)?.name}</b>
      <p>{p.laboratory} · {p.report_ref} · {new Date(p.sampled_at).toLocaleString('ar')} · {p.quality}</p>
      <p dir="ltr">{Object.entries(p.observed).map(([k, v]) => (units[k] ?? k) + ' ' + v).join(' · ')}</p>
      <p>{p.risks.map(describe).join('، ')}</p>
      {p.independent && available(p.source_id) ?
        <button type="button" disabled={busy} onClick={() => send(p.source_id, { approves_sample_id: p.sample_id })}>
          اعتماد ثانٍ للعينة {p.sample_id}
        </button> : <p>تتطلب العينة مختصاً آخر ومصدراً متاحاً.</p>}
    </article>)}
    {view.can_sample && active.length > 0 && <form onSubmit={e => {
      e.preventDefault();
      const data = new FormData(e.currentTarget);
      const text = (key: string) => String(data.get(key) ?? '').trim();
      const observed = Object.fromEntries(Object.keys(units).filter(k => text(k)).map(k => [k, text(k)]));
      void send(source, { quality, sampled_at: new Date(text('time')).toISOString(), ec_ds_m: text('ec_ds_m'),
        laboratory: text('lab') || undefined, report_ref: text('ref') || undefined, ...observed }, e.currentTarget);
    }}>
      <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2">
        <legend>تسجيل عينة مستقلة للمصدر</legend>
        <label>مصدر العينة<select required value={available(source) ? source : ''} onChange={e => select(e.target.value)}>
          <option value="">اختر مصدراً مرتبطاً</option>
          {active.map(s => <option key={s.source_id} value={s.source_id}>{s.name}</option>)}
        </select></label>
        <label>درجة القياس<select value={quality} onChange={e => grade(e.target.value)}>
          <option value="measured">قياس فقط</option>
          {view.can_approve && <option value="field_validated">متحقق ميدانياً</option>}
          {view.can_approve && <option value="certified">مصدّق مختبرياً</option>}
        </select></label>
        <label>وقت العينة المحلي<input required type="datetime-local" name="time" /></label>
        {Object.entries(units).map(([name, label]) => <label key={name} dir="ltr">{label}
          <input type="number" name={name} min="0" max={name === 'ph' ? 14 : undefined}
            step="0.000001" required={name === 'ec_ds_m'} /></label>)}
        <label>المختبر<input name="lab" required={quality !== 'measured'} maxLength={200} pattern=".*\S.*" /></label>
        <label>مرجع التقرير<input name="ref" required={quality !== 'measured'} maxLength={200} pattern=".*\S.*" /></label>
        <button disabled={!available(source)}>حفظ عينة المصدر</button>
      </fieldset>
    </form>}
  </section>;
}
