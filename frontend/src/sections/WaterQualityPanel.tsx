import { useEffect, useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { useFieldContextStore } from '../hooks/useFieldContext';
import { useSelectedField } from '../hooks/useSelectedField';
import { getAuthScope } from '../lib/authStorage';
import { commandId } from '../lib/commandId';
import { western } from '../lib/sessionRequests';
import { WATER_SOURCE_OPTIONS } from '../lib/waterFieldOps';
import {
  aboveLimit, measurementSources, observationLabels, recordMeasurement,
  type Measurement, type MeasurementResult, type Observation, type SourceScope, type WaterSource,
} from '../services/waterQuality';

const inputClass = 'block w-full rounded border border-sahool-border bg-sahool-surface p-2';
const buttonClass = 'rounded bg-emerald-700 px-3 py-2 text-white disabled:opacity-50';
const columns = Object.keys(observationLabels) as Observation[];
type Readings = Partial<Record<Observation, string>>;

function measurement(at: string, values: Readings): Measurement | null {
  const time = Date.parse(at);
  if (!(time >= Date.UTC(1950, 0) && time <= Date.now())) return null;
  const observations: Readings = {};
  for (const key of columns) {
    const raw = western(values[key] ?? '');
    if (!raw) continue;
    if (!/^(?:\d{1,6}(?:\.\d{1,6})?|\.\d{1,6})$/.test(raw) || (key === 'ph' && Number(raw) > 14)) return null;
    observations[key] = raw;
  }
  if (!Object.keys(observations).length) return null;
  return {sampled_at: new Date(time).toISOString(), quality: 'measured', ...observations};
}

function Target({source}: {source: WaterSource}) {
  return (
    <div className="rounded border border-sahool-border p-3 break-words">
      <p className="font-semibold">{source.name} · <bdi>{source.water_source_id}</bdi></p>
      <p>مزرعة المشروع <bdi>{source.project_farm_id ?? 'غير محددة'}</bdi></p>
      <p>الحقول المرتبطة بالمصدر والمشروع</p>
      <ul className="list-disc ps-4">
        {source.affected_fields.map(field => <li key={field.field_id}>
          {field.name} · <bdi>{field.field_id}</bdi> · المزرعة <bdi>{field.farm_id ?? 'غير محددة'}</bdi>
        </li>)}
      </ul>
      <p>{source.maximum_allowed_ec_ds_m === null ? 'لا يوجد حد توصيلية معتمد للمصدر.' :
        <>حد التوصيلية المعتمد <bdi>{source.maximum_allowed_ec_ds_m} dS/m</bdi></>}</p>
    </div>
  );
}

type Review = {sample: Measurement; key: string};
function SampleForm({scope, source, refresh}: {scope: SourceScope; source: WaterSource; refresh: () => void}) {
  const [at, setAt] = useState('');
  const [values, setValues] = useState<Readings>({});
  const [review, setReview] = useState<Review>();
  const [agreed, setAgreed] = useState(false);
  const [result, setResult] = useState<MeasurementResult>();
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  const draft = measurement(at, values);
  const high = review && aboveLimit(source, review.sample);
  function edit() {
    setReview(undefined);
    setAgreed(false);
    setResult(undefined);
  }
  async function record() {
    if (!review || !agreed || pending.current || (result && result.state !== 'unknown')) return;
    const request = new AbortController();
    pending.current = request;
    setBusy(true);
    const next = await recordMeasurement(scope, source, review.sample, review.key, request.signal);
    if (request.signal.aborted || request !== pending.current) return;
    pending.current = null;
    setResult(next);
    setBusy(false);
  }
  return (
    <div className="space-y-3">
      <Target source={source}/>
      {!review && <>
        <label className="block">وقت أخذ العينة بتوقيت جهازك
          <input type="datetime-local" className={inputClass} value={at} onChange={e => setAt(e.target.value)} />
        </label>
        <p>أدخل قراءة فعلية واحدة على الأقل. اترك القيم المجهولة فارغة. وحدة الكلوريد هنا mg/L.</p>
        <div className="grid gap-3 sm:grid-cols-2">
          {columns.map(key => <label key={key}>{observationLabels[key]}
            <input dir="ltr" inputMode="decimal" className={inputClass} value={values[key] ?? ''}
              onChange={e => setValues({...values, [key]: e.target.value})} />
          </label>)}
        </div>
        {!draft && (at || Object.keys(values).length > 0) && <p className="text-ops-warning">
          تحقق من الوقت والقراءات. استخدم أرقاماً غير سالبة حتى ست منازل عشرية ودرجة حموضة لا تتجاوز 14.
        </p>}
        <button type="button" className={buttonClass} disabled={!draft}
          onClick={() => draft && setReview({sample: draft, key: commandId()})}>مراجعة العينة دون حفظ</button>
      </>}
      {review && <>
        <h4 className="font-semibold">قياس أولي · <bdi>{new Date(review.sample.sampled_at).toLocaleString('ar')}</bdi></h4>
        <ul>
          {columns.map(k => review.sample[k] !== undefined &&
            <li key={k}>{observationLabels[k]} · <bdi>{review.sample[k]}</bdi></li>)}
        </ul>
        {high ? <p role="alert" className="text-ops-warning">
          تتجاوز التوصيلية الحد المعتمد. قد يتوقف استخدام المصدر احترازياً في جميع الحقول المرتبطة به.
        </p> : <p>هذا القياس لا يرفع أي حظر قائم على المصدر.</p>}
        {!result && <label className="flex gap-2">
          <input type="checkbox" checked={agreed} disabled={busy} onChange={e => setAgreed(e.target.checked)} />
          راجعت المصدر والحقول والقراءات والوحدات وأثر التسجيل
        </label>}
        {busy && <p role="status">جارٍ تسجيل العينة…</p>}
        {result?.state === 'recorded' && <p role="status">
          سُجّلت العينة <bdi>{result.sampleId}</bdi> كقياس أولي دون اعتماد أو تشغيل ريّ.
        </p>}
        {result?.state === 'unknown' && <p role="alert">
          تعذّر التأكد من الحفظ. أعد إرسال الطلب نفسه لتجنب تسجيل عينة ثانية.
        </p>}
        {result?.state === 'changed' && <p role="alert">تغيّر نطاق المصدر أو حدّه. حدّث قائمة المصادر وأعد المراجعة.</p>}
        {result?.state === 'denied' && <p role="alert">تعذّر التحقق من صلاحية التسجيل لجميع المزارع المرتبطة.</p>}
        {result?.state === 'invalid' && <p role="alert">رفض الخادم العينة. راجع الوقت والقيم ووحداتها وتوافق الأيونات.</p>}
        <div className="flex gap-2 flex-wrap">
          {(!result || result.state === 'unknown') &&
            <button type="button" className={buttonClass} disabled={busy || !agreed} onClick={() => void record()}>
              {result ? 'إعادة الطلب نفسه' : 'تأكيد تسجيل العينة'}
            </button>}
          {(!result || result.state === 'invalid') &&
            <button type="button" disabled={busy} onClick={edit}>تعديل القراءات</button>}
          {result && ['recorded', 'changed', 'denied'].includes(result.state) &&
            <button type="button" className={buttonClass} onClick={refresh}>تحديث المصادر</button>}
        </div>
      </>}
    </div>
  );
}

function Sources({scope, refresh}: {scope: SourceScope; refresh: () => void}) {
  const {tenant, actor, field} = scope;
  const [rows, setRows] = useState<WaterSource[] | null>();
  const [selected, setSelected] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    void measurementSources({tenant, actor, field}, controller.signal).then(data => {
      if (!controller.signal.aborted) setRows(data);
    });
    return () => controller.abort();
  }, [tenant, actor, field]);
  if (rows === undefined) return <p role="status">جارٍ جلب المصادر…</p>;
  if (!rows?.length) return <>
    <p role="status">{rows ? 'لا توجد مصادر نشطة متاحة لكامل نطاق صلاحياتك.' : 'تعذّر التحقق من مصادر الحقل.'}</p>
    <button type="button" className={buttonClass} onClick={refresh}>تحديث المصادر</button>
  </>;
  const source = rows.find(s => s.water_source_id === selected);
  return <>
    <label className="block">مصدر الري المرتبط بالحقل
      <select className={inputClass} value={selected} onChange={e => setSelected(e.target.value)}>
        <option value="">اختر المصدر</option>
        {rows.map(s => <option key={s.water_source_id} value={s.water_source_id}>
          {s.name} · {WATER_SOURCE_OPTIONS.find(o => o.key === s.source_type)?.label_ar} · {s.water_source_id}
        </option>)}
      </select>
    </label>
    {source && <SampleForm key={source.scope_digest} source={source} scope={scope} refresh={refresh}/>}
  </>;
}

function FieldSelector({tenant, actor}: Omit<SourceScope, 'field'>) {
  const fields = useSelectedField({autoSelect: false});
  const choices = useFieldContextStore(state => state.userChoices);
  const [revision, setRevision] = useState(0);
  const field = fields.field && fields.fieldId === fields.storedFieldId ? fields.field.id : '';
  if (fields.isLoading) return <p>جارٍ جلب الحقول…</p>;
  if (fields.isError) return <p>تعذّر جلب الحقول.</p>;
  if (!fields.options.length) return <p>لا توجد حقول متاحة.</p>;
  return <>
    <label className="block">حقل مصدر العينة
      <select className={inputClass} value={field} onChange={e => fields.setFieldId(e.target.value || null)}>
        <option value="">اختر الحقل</option>
        {fields.options.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
      </select>
    </label>
    {field && <Sources key={JSON.stringify([field, choices, fields.selectedAt, revision])}
      scope={{tenant, actor, field}} refresh={() => setRevision(n => n + 1)} />}
  </>;
}

function Disclosure(props: Omit<SourceScope, 'field'>) {
  const [open, setOpen] = useState(false);
  return (
    <section className="space-y-3 rounded-xl border border-sahool-border bg-sahool-surface p-4 text-sm text-sahool-text">
      <button type="button" className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)}>
        تسجيل قياس أولي لمصدر ريّ مرتبط بحقل
      </button>
      {open && <>
        <p>هذا سجل مستقل عن حاسبة الماء ونتائج المختبر. لا يمنح إذناً بالري وقد يوقف استخدام المصدر احترازياً.</p>
        <FieldSelector {...props}/>
      </>}
    </section>
  );
}

export default function WaterQualityPanel() {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(state => state.user);
  if (!identity?.[0] || user?.id == null || user.tenant_id !== identity[0] ||
      !['owner', 'manager', 'agronomist'].includes(user.role)) return null;
  const tenant = identity[0], actor = String(user.id);
  if (getAuthScope() !== JSON.stringify([tenant, actor])) return null;
  return <Disclosure key={JSON.stringify(identity)} tenant={tenant} actor={actor}/>;
}
