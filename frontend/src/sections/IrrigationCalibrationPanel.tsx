import { useEffect, useRef, useState } from 'react';
import { useSeasons } from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { useFieldContextStore } from '../hooks/useFieldContext';
import { useSelectedField } from '../hooks/useSelectedField';
import { getAuthScope } from '../lib/authStorage';
import { typedNumber } from '../lib/typedNumber';
import {
  requestIrrigationCalibration,
  type CalibrationChange, type CalibrationPreview, type CalibrationResult, type CalibrationScope,
} from '../services/api/irrigationCalibration';

const notice: Record<Exclude<CalibrationResult['state'], 'preview'>, string> = {
  denied: 'تحقّق من صلاحية المعايرة والوصول إلى مزرعة الحقل.',
  invalid: 'تحقّق من الدليل والقيمة المحفوظة وصلاحية المراجعة وتاريخ الانتهاء.',
  changed: 'تعذّرت مطابقة الموسم أو المرحلة أو الدليل بالقيمة المعتمدة. حدّث البيانات وأعد المعاينة.',
  inactive: 'لا توجد معايرة سارية لهذه المرحلة لإلغائها.',
  unverified: 'تعذّر التحقق من الردّ. أعد المعاينة للتحقق من الحالة قبل أي تأكيد جديد.',
  confirmed: 'سُجّل التغيير لهذه المرحلة. لم يُرسل أمر ريّ.',
};
const inputClass = 'block w-full rounded border bg-sahool-surface p-2';
const buttonClass = 'rounded bg-emerald-700 px-3 py-1.5 text-white disabled:opacity-50';
type Mode = '' | 'review' | 'evidence' | 'revoke';

function buildChange(mode: Mode, reference: string, hash: string, raw: string, until: string): CalibrationChange | null {
  const ref = reference.trim();
  if (!mode || !ref || ref.length > 512) return null;
  if (mode !== 'review' && !/^[a-f0-9]{64}$/.test(hash.trim())) return null;
  const evidence = {evidence_ref: ref, evidence_sha256: hash.trim()};
  if (mode === 'revoke') return {action: 'revoke', ...evidence};
  if (!(Date.parse(until) > Date.now())) return null;
  const valid_until = new Date(until).toISOString();
  if (mode === 'review') {
    return /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(ref)
      ? {action: 'activate', review_id: ref, valid_until} : null;
  }
  try {
    const fraction = typedNumber('كسر الماء المتاح', raw);
    return fraction !== null && fraction >= 0.30 && fraction <= 0.70
      ? {action: 'activate', raw_fraction: fraction, valid_until, ...evidence} : null;
  } catch { return null; }
}

function ReviewTarget({target, scope}: {target: CalibrationPreview; scope: CalibrationScope}) {
  return (
    <div className="space-y-1 rounded border p-3 text-sm break-words">
      <h4 className="font-semibold">معاينة {target.action === 'activate' ? 'التفعيل' : 'الإلغاء'}</h4>
      <p>الحقل <bdi>{scope.field}</bdi> · المزرعة <bdi>{target.farm ?? 'غير مرتبطة'}</bdi> · الإقليم <bdi>{target.region}</bdi></p>
      <p>الموسم <bdi>{scope.season}</bdi> · الزراعة <bdi>{scope.sowing}</bdi> · الريّ <bdi>{target.irrigation ?? 'غير محدّد'}</bdi></p>
      <p>المحصول <bdi>{target.crop}</bdi> · الصنف <bdi>{scope.cultivar || 'غير محدّد'}</bdi> · المرحلة <bdi>{target.stage}</bdi></p>
      <p>المعايرة السارية {target.previous === null ? 'غير موجودة' :
        <><bdi>{target.previous}</bdi> حتى <bdi>{target.previousUntil}</bdi></>}</p>
      {target.fraction !== null && <p>الكسر المقترح <bdi>{target.fraction}</bdi> حتى <bdi>{target.until}</bdi></p>}
      <p>{target.effect}</p>
      {target.unchanged && <p>هذا التغيير مسجّل مسبقاً.</p>}
      {target.blocked && <p>عالج سبب التعذّر قبل التفعيل.</p>}
    </div>
  );
}

function CalibrationForm({scope}: {scope: CalibrationScope}) {
  const [mode, setMode] = useState<Mode>('');
  const [reference, setReference] = useState('');
  const [hash, setHash] = useState('');
  const [raw, setRaw] = useState('');
  const [until, setUntil] = useState('');
  const [approved, setApproved] = useState(false);
  const [result, setResult] = useState<CalibrationResult>();
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const change = buildChange(mode, reference, hash, raw, until);
  const target = result?.state === 'preview' ? result.target : undefined;
  function resetReview() {
    setResult(undefined);
    setApproved(false);
  }
  async function submit(reviewed?: CalibrationPreview) {
    if (pending.current || !change || (reviewed && (!approved || reviewed !== target))) return;
    const request = new AbortController();
    pending.current = request;
    resetReview();
    setBusy(true);
    const next = await requestIrrigationCalibration(scope, change, request.signal, reviewed);
    if (request.signal.aborted || pending.current !== request) return;
    pending.current = null;
    setBusy(false);
    setResult(next);
  }
  return (
    <div className="space-y-3">
      <p>تُطبّق المعايرة على مرحلة النمو الحالية للموسم <bdi>{scope.season}</bdi> فقط، وقد تغيّر حساب توصية الريّ.</p>
      <fieldset className="grid gap-2 sm:grid-cols-2" disabled={busy}>
        <label>الإجراء
          <select className={inputClass} value={mode} onChange={e => {
            resetReview();
            setMode(e.target.value as Mode);
            setReference(''); setHash(''); setRaw(''); setUntil('');
          }}>
            <option value="">اختر إجراءً</option>
            <option value="review">تفعيل بمراجعة معتمدة</option>
            <option value="evidence">تفعيل بدليل موثّق</option>
            <option value="revoke">إلغاء معايرة سارية</option>
          </select>
        </label>
        {mode && <label>{mode === 'review' ? 'معرّف المراجعة المعتمدة' : 'مرجع الدليل'}
          <input className={inputClass} maxLength={512} value={reference}
            onChange={e => { resetReview(); setReference(e.target.value); }} />
        </label>}
        {mode && mode !== 'review' && <label>بصمة الدليل SHA-256
          <input dir="ltr" className={inputClass} maxLength={64} value={hash}
            onChange={e => { resetReview(); setHash(e.target.value.toLowerCase()); }} />
        </label>}
        {mode === 'evidence' && <label>كسر الماء المتاح بسهولة RAW المعتمد من 0.30 إلى 0.70
          <input dir="ltr" className={inputClass} inputMode="decimal" value={raw}
            onChange={e => { resetReview(); setRaw(e.target.value); }} />
        </label>}
        {mode && mode !== 'revoke' && <label>انتهاء التفعيل بتوقيت جهازك
          <input type="datetime-local" className={inputClass} value={until}
            onChange={e => { resetReview(); setUntil(e.target.value); }} />
        </label>}
      </fieldset>
      {mode && <button type="button" className={buttonClass} disabled={!change || busy}
        onClick={() => void submit()}>معاينة دون حفظ</button>}
      {busy && <p role="status">جارٍ التحقق من الطلب…</p>}
      {result && result.state !== 'preview' && <p role="status">{notice[result.state]}</p>}
      {target && <ReviewTarget scope={scope} target={target} />}
      {target && !target.blocked && !target.unchanged && (
        <>
          <label className="flex gap-2">
            <input type="checkbox" checked={approved} onChange={e => setApproved(e.target.checked)} />
            راجعت الحقل والموسم والمرحلة والدليل وأوافق على هذا التغيير
          </label>
          <button type="button" className={buttonClass} disabled={!change || !approved || busy}
            onClick={() => void submit(target)}>
            {target.action === 'activate' ? 'تأكيد التفعيل' : 'تأكيد الإلغاء'}
          </button>
        </>
      )}
    </div>
  );
}

type Account = Pick<CalibrationScope, 'actor' | 'tenant'>;
function FieldCalibration({account}: {account: Account}) {
  const fields = useSelectedField({autoSelect: false});
  const choices = useFieldContextStore(state => state.userChoices);
  const field = fields.field && fields.fieldId === fields.storedFieldId ? fields.field.id : '';
  const seasons = useSeasons(field || undefined);
  const active = (seasons.data ?? []).filter(s => s.status === 'active');
  const season = active.length === 1 ? active[0] : null;
  if (fields.isError) return <p>تعذّر جلب الحقول.</p>;
  if (fields.isLoading) return <p>جارٍ جلب الحقول…</p>;
  if (!fields.options.length) return <p>لا توجد حقول متاحة.</p>;
  return (
    <div className="space-y-3">
      <label>حقل المعايرة
        <select className={inputClass} value={field} onChange={e => fields.setFieldId(e.target.value || null)}>
          <option value="">اختر الحقل</option>
          {fields.options.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
        </select>
      </label>
      {field && (seasons.isLoading ? <p>جارٍ جلب الموسم…</p> :
        seasons.isError ? <p>تعذّر جلب الموسم النشط.</p> :
        season?.field_id === field && season.tenant_id === account.tenant &&
          season.season_id && season.sowing_date && Array.isArray(season.crops) && season.crops.length === 1 && season.crops[0] ?
          <CalibrationForm key={JSON.stringify([field, fields.selectedAt, choices, season.season_id, season.sowing_date,
            season.crops, season.cultivar, season.irrigation_type])}
            scope={{...account, field, season: season.season_id, sowing: season.sowing_date, cultivar: season.cultivar ?? null}} />
          : <p>اختر حقلاً له موسم نشط واحد ومحصول واحد وتاريخ زراعة معروف.</p>)}
    </div>
  );
}

function Disclosure({account}: {account: Account}) {
  const [open, setOpen] = useState(false);
  return (
    <section className="space-y-3 rounded-xl border border-sahool-border bg-sahool-surface p-4 text-sm text-sahool-text">
      <button type="button" className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)}>
        معايرة عتبة الريّ للحقل
      </button>
      {open && <FieldCalibration account={account}/>}
    </section>
  );
}

export default function IrrigationCalibrationPanel() {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(state => state.user);
  if (!identity?.[0] || user?.id == null || user.tenant_id !== identity[0] ||
      !['owner', 'manager', 'agronomist'].includes(user.role)) return null;
  const tenant = identity[0], actor = String(user.id);
  if (getAuthScope() !== JSON.stringify([tenant, actor])) return null;
  return <Disclosure key={JSON.stringify(identity)} account={{tenant, actor}} />;
}
