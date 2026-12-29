import { useEffect, useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { assertInspectionSession, inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { taskTypeLabel } from '../lib/taskTypeLabels';
import { asApiError } from '../services/api/auth';
import { fetchFarmerRecord, submitExtension, type FarmerAction, type FarmerRecord } from '../services/api/extensionImpact';

const button = 'rounded-xl border border-slate-600 px-4 py-2 hover:border-emerald-400 disabled:opacity-50';
const input = 'mt-1 block w-full rounded-lg border border-slate-600 bg-slate-900 p-2';

export default function ExtensionFarmerPanel({fieldId, seasonId}: {fieldId:string; seasonId?:string | null}) {
  const identity = useAuthSessionQueryIdentity();
  const context = inspectionScope(identity, useAuthStore(s => s.token));
  if (import.meta.env.VITE_EXTENSION_EVIDENCE !== 'true' || !fieldId.trim() || !seasonId?.trim()
    || !context || normalizeRole(identity?.[2]) !== 'worker') return null;
  return <ScopedFarmer key={JSON.stringify([identity, fieldId, seasonId])}
    context={context} fieldId={fieldId} seasonId={seasonId} />;
}

function FarmerActions({row, send}: {row: FarmerRecord; send: (action: FarmerAction) => void}) {
  const [reason, setReason] = useState('');
  const [reviewer, setReviewer] = useState('');
  const [expiry, setExpiry] = useState('');
  const validReason = Array.from(reason.trim()).length >= 3 && !/\p{Cc}/u.test(reason);
  const end = Date.parse(expiry);
  function canGrant() {
    const now = Date.now();
    return !!reviewer.trim() && !/\p{Cc}/u.test(reviewer) && end > now && end <= now + 365 * 86400000;
  }
  return <div className="space-y-4">
    {row.pending_task_id ? <fieldset className="space-y-2">
      <legend>مهمة بانتظار ردك · <bdi>{taskTypeLabel(row.pending_task_type)}</bdi></legend>
      {row.pending_task_stale ? <p role="alert" className="text-amber-200">
        أدلة المهمة لم تعد محدثة. لا يمكنك قبول التوصية الآن. يمكنك رفضها مع توضيح السبب.
      </p> : row.pending_task_type === 'scouting' && row.pending_scouting_reason &&
        <p className="break-words">سبب الاستكشاف · <bdi>{row.pending_scouting_reason}</bdi></p>}
      <p className="break-all">راجع المهمة <bdi>{row.pending_task_id}</bdi> قبل تسجيل ردك.</p>
      <label>سبب القرار (من 3 إلى 500 حرف)
        <input className={input} value={reason} maxLength={500} onChange={event => setReason(event.target.value)} />
      </label>
      <div className="flex flex-wrap gap-2">
        {(['accepted', 'rejected'] as const).map(decision => <button key={decision} className={button} type="button"
          disabled={!validReason || (decision === 'accepted' && row.pending_task_stale)}
          onClick={() => row.pending_task_id && send({
            kind:'response', task_id:row.pending_task_id, decision, reason:reason.trim(),
          })}>{decision === 'accepted' ? 'قبول التوصية' : 'رفض التوصية'}</button>)}
      </div>
    </fieldset> : <p role="status">{row.farmer_decision
      ? <>آخر رد مسجّل · {row.farmer_decision === 'accepted' ? 'قبول' : 'رفض'} · <bdi>{row.decision_reason}</bdi></>
      : 'لا توجد مهمة بانتظار ردك في السجل الحالي.'}</p>}

    <fieldset className="space-y-2 border-t border-slate-700 pt-3">
      <legend>إذن مشاركة سجل الموسم لمراجعة الأثر فقط</legend>
      {row.consent_active && row.reviewer_id && row.expires_at ? <>
        <p>المراجع <bdi>{row.reviewer_id}</bdi> · نهاية الإذن <bdi>{new Date(row.expires_at).toLocaleString('ar')}</bdi> بتوقيت جهازك</p>
        <button type="button" className={button} onClick={() => row.reviewer_id && send({
          kind:'consent', reviewer_id:row.reviewer_id, purpose:'impact_review', grant:false,
        })}>سحب إذن المشاركة</button>
      </> : <>
        <p>يتيح الإذن للمراجع المحدد الاطلاع على سجل الأدلة ومؤشرات الأثر، بما فيها البيانات المالية المتاحة.</p>
        <label className="block">معرّف المراجع
          <input className={input} maxLength={50} value={reviewer} onChange={event => setReviewer(event.target.value)} />
        </label>
        <label className="block">انتهاء الإذن بتوقيت جهازك خلال 365 يومًا
          <input type="datetime-local" className={input} value={expiry} onChange={event => setExpiry(event.target.value)} />
        </label>
        <button className={button} type="button" disabled={!canGrant()} onClick={() => canGrant() && send({
          kind:'consent', reviewer_id:reviewer.trim(), purpose:'impact_review', grant:true, expires_at:new Date(end).toISOString(),
        })}>منح إذن المشاركة</button>
      </>}
    </fieldset>
  </div>;
}

function ScopedFarmer({fieldId, seasonId, context}: {fieldId:string; seasonId:string; context:InspectionScope}) {
  const [record, setRecord] = useState<FarmerRecord | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  async function load(action?: FarmerAction) {
    if (pending.current || (record?.pending_task_stale && action?.kind === 'response' && action.decision === 'accepted')) return;
    const controller = new AbortController();
    const scope = {fieldId, seasonId, expectedAuthScope:context.authScope, signal:controller.signal};
    pending.current = controller;
    setBusy(true);
    setRecord(null);
    setError('');
    try {
      assertInspectionSession(context);
      if (action && record) {
        await submitExtension(scope, record.revision, action);
        if (scope.signal.aborted) return;
        assertInspectionSession(context);
      }
      const next = await fetchFarmerRecord(scope);
      assertInspectionSession(context);
      if (action && record && next.revision <= record.revision) throw new Error('Stale farmer record');
      if (!scope.signal.aborted) setRecord(next);
    } catch (e) {
      const status = asApiError(e).response?.status;
      if (!scope.signal.aborted) setError(status === 409 ? 'تغيّر السجل. اقرأه مجددًا قبل تعديل قرارك.' :
        status === 401 || status === 403 || status === 404 ? 'سجل المزارع غير متاح لهذا الحساب والحقل والموسم.' :
        'تعذّر تأكيد حالة السجل. اقرأه مجددًا قبل إعادة المحاولة.');
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!scope.signal.aborted) setBusy(false);
    }
  }
  return <section aria-label="سجل المزارع" dir="rtl"
    className="space-y-3 rounded-2xl border border-slate-800 bg-slate-950/70 p-5 text-sm text-slate-100">
    <h2 className="text-base font-bold">سجل المزارع لموسم <bdi>{seasonId}</bdi></h2>
    <p>توصيات إرشادية فقط. تسجيل القرار لا يشغّل المعدات ولا يثبت التنفيذ.</p>
    <button type="button" disabled={busy} className={button} onClick={() => void load()}>
      {busy ? 'جارٍ التحقق…' : record ? 'تحديث السجل' : 'عرض سجل المزارع'}
    </button>
    {error && <p role="alert">{error}</p>}
    {record && <FarmerActions row={record} send={action => void load(action)} />}
  </section>;
}
