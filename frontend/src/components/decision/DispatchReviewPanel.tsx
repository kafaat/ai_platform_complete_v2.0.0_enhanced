import { useRef, useState } from 'react';
import { selectLifecycleMpcSeason } from '../../lib/energyLifecycleEvidence';
import { useEvaluateDispatch, useSeasons } from '../../hooks/useApi';
import { useRecordDispatchAssessment } from '../../hooks/useDecisionDeep';
import { useSelectedField } from '../../hooks/useSelectedField';
import { httpStatusOf } from '../../lib/decisionDeep';
import { dispatchStateLabel } from '../../lib/decisionRuntime';

function describeFailure(error: unknown) {
  const status = httpStatusOf(error);
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  const code = (detail as { code?: string } | undefined)?.code;
  if (status === 404) {
    return typeof detail === 'string' && detail.includes('SAHOOL_DECISION_DISPATCH')
      ? 'ميزة التوزيع غير مفعّلة في هذه البيئة.'
      : 'تعذّر العثور على المورد المطلوب.';
  }
  if (status === 409) {
    return code === 'server_dispatch_authorization_required' ||
      code === 'legacy_dispatch_writer_retired_after_decision_sor_cutover'
      ? 'يلزم تفويض الخادم عبر خطة تنفيذ معتمدة. لا يمكن إصدار أمر من هنا.'
      : 'تعارض الطلب مع الحالة الحالية. راجع سجل القرار.';
  }
  if (status === 403) return 'لا تملك صلاحية هذا الإجراء.';
  return 'تعذّر تأكيد الرد. راجع سجل القرار قبل المحاولة مجدداً.';
}

function IrrigationPlanLink({ fieldId }: { fieldId: string }) {
  const seasons = useSeasons(fieldId);
  const season = selectLifecycleMpcSeason(fieldId, seasons.data, seasons.isError || seasons.isPlaceholderData);
  const href = '/fields/' + encodeURIComponent(fieldId) + '/workspace?tab=irrigation';
  return (
    <a className="block underline text-emerald-300"
      href={season ? href + '&season_id=' + encodeURIComponent(season) : href}>
      {season ? 'راجع خطة الري اليدوي للموسم النشط' : 'مساحة الري للحقل · لم يتأكد الموسم النشط'}
    </a>
  );
}

export default function DispatchReviewPanel() {
  const { fieldId } = useSelectedField();
  // A late mutation for the previous field cannot update this observer.
  return <Review key={fieldId ?? ''} fieldId={fieldId || undefined} />;
}

function Review({ fieldId }: { fieldId?: string }) {
  const [recId, setRecId] = useState('');
  const [action, setAction] = useState('irrigation');
  const [risk, setRisk] = useState('MEDIUM');
  const [governing, setGoverning] = useState(true);
  const preview = useEvaluateDispatch();
  const record = useRecordDispatchAssessment();
  const submitting = useRef(false);
  const locked = preview.isPending || record.isPending;
  const audit = preview.data;
  const state = audit?.dry_run === true ? audit.state : undefined;
  const canRecord = fieldId && (state === 'blocked' || state === 'pending_approval');
  const request = {
    recommendation_id: recId.trim(), field_id: fieldId, action_type: action,
    risk_level: risk, has_governing_data: governing,
  };
  const result = record.data;
  const error = record.error ?? preview.error;
  const control = 'px-2 py-1 rounded-lg bg-slate-900 border border-slate-700';
  const reset = () => {
    preview.reset();
    record.reset();
    submitting.current = false;
  };

  return (
    <section className="rounded-2xl border border-slate-800 p-4 space-y-3 text-xs text-slate-200" dir="rtl">
      <h2 className="text-sm font-bold">معاينة قرار التوزيع</h2>
      <p>المعاينة لا تسجّل أمراً ولا تشغّل جهازاً.</p>
      <fieldset disabled={locked} onChange={reset} className="flex flex-wrap gap-2 items-center">
        <input className={control} value={recId} onChange={e => setRecId(e.target.value)}
          aria-label="معرّف التوصية" placeholder="معرّف التوصية" />
        <select className={control} aria-label="نوع الإجراء" value={action} onChange={e => setAction(e.target.value)}>
          {['irrigation', 'fertigation', 'spray', 'harvest', 'other'].map(a => <option key={a}>{a}</option>)}
        </select>
        <select className={control} aria-label="درجة الخطر" value={risk} onChange={e => setRisk(e.target.value)}>
          {['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'].map(r => <option key={r}>{r}</option>)}
        </select>
        <label><input type="checkbox" checked={governing} onChange={e => setGoverning(e.target.checked)} /> بيانات حاكمة متوفّرة</label>
        <button type="button" className="rounded-lg bg-emerald-800 px-3 py-1 disabled:opacity-50"
          disabled={!request.recommendation_id || !record.isIdle}
          onClick={() => { if (!locked) preview.mutate(request); }}>
          {preview.isPending ? 'جارٍ التقييم…' : 'عاين (بلا تنفيذ)'}
        </button>
      </fieldset>
      <div role="status" className="space-y-2">
        {error ? <p className="text-amber-200">{describeFailure(error)}</p> : audit && (
          <>
            <p>{state ? dispatchStateLabel(state) : 'لم يؤكّد الخادم حالة المعاينة'} · معاينة فقط</p>
            {audit.reason_ar && <p>{audit.reason_ar}</p>}
            {typeof audit.required_approvals === 'number' && <p>موافقات مطلوبة {audit.required_approvals}</p>}
            {!!audit.halt_breaches?.length && <p>خروق حاجبة {audit.halt_breaches.length}</p>}
            {state === 'ready' && <p>يلزم تفويض الخادم عبر خطة تنفيذ معتمدة.</p>}
            {canRecord && record.isIdle && (
              <button type="button" className={control} onClick={() => {
                if (submitting.current) return;
                submitting.current = true;
                record.mutate(request);
              }}>سجّل التقييم فقط</button>
            )}
            {!fieldId && <p>اختر الحقل قبل التسجيل.</p>}
            {record.isPending && <p>جارٍ تسجيل التقييم…</p>}
            {record.isSuccess && <p>{result?.status === 'not_executed' && result.decision_id
              ? 'سُجّل التقييم دون تنفيذ برقم ' + result.decision_id
              : 'لم يؤكّد الخادم تسجيل التقييم. راجع السجل.'}</p>}
          </>
        )}
      </div>
      {fieldId && action === 'irrigation' && (state === 'ready' || httpStatusOf(error) === 409) && (
        <IrrigationPlanLink fieldId={fieldId} />
      )}
    </section>
  );
}
