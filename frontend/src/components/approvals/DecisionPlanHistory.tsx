import { TaskPlanning, PlanActions, type Reload } from './PlanActions';
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity } from '../../hooks/useAuth';
import { useSeasons } from '../../hooks/useApi';
import { useSelectedField } from '../../hooks/useSelectedField';
import { getAuthScope } from '../../lib/authStorage';
import {
  loadIrrigationCandidates, nonempty, sha256, validatedReview, type IrrigationWorkflowCandidate, type DeliveryRecord,
} from '../../services/api/decisionPlanHistory';

function DeliveryHistory({ requests, grant }: { requests?: DeliveryRecord[]; grant: string }) {
  if (!Array.isArray(requests) || requests.some(x => !nonempty(x?.execution_request_id) ||
      x.dispatch_authorization_id !== grant)) return <p>حالة الطلب غير متاحة.</p>;
  if (!requests.length) return <p>لا طلبات محفوظة لهذا التفويض.</p>;
  return <ol>{requests.map(r => {
    const receipt = nonempty(r.delivery_attempt_id) && nonempty(r.receipt_id) &&
      ['accepted', 'failed'].includes(r.request_state);
    const verified = receipt && nonempty(r.verified_outcome_id) && (r.verification_state === 'verified_failure' ||
      (r.request_state === 'accepted' && r.verification_state === 'verified_success'));
    return <li key={r.execution_request_id} className="mt-2 border-t py-2">
      <p>طلب محفوظ {r.execution_request_id} · {r.request_state}
        {r.run_opening != null && <> · الفتحة {r.run_opening}</>}</p>
      <p>{r.delivery_attempt_id ? 'محاولة التسليم ' + r.delivery_attempt_id : 'لا محاولة تسليم مسجّلة'}</p>
      <p>{receipt ? 'إيصال مطابق ' + r.receipt_id : 'لم يثبت إيصال مطابق'}</p>
      {verified ? <>
        <p>نتيجة متحقّقة {r.verified_outcome_id} · {r.verification_state === 'verified_success' ? 'نجاح' : 'فشل'}</p>
        {Array.isArray(r.attributions) && r.attributions.map(a => nonempty(a?.learning_attribution_id) && nonempty(a.model_id)
          ? <p key={a.learning_attribution_id}>إسناد التعلّم {a.learning_attribution_id} · النموذج {a.model_id}</p> : null)}
      </> : <p>لا نتيجة متحقّقة. قبول التسليم لا يثبت التنفيذ.</p>}
    </li>;
  })}</ol>;
}

export function PlanRecord({ candidate, reload }: { candidate: IrrigationWorkflowCandidate; reload?: Reload }) {
  const plan = candidate.plan_history;
  if (candidate.review_state !== 'approved') return null;
  if (reload && plan === null && candidate.decision_value?.task_source) {
    return <TaskPlanning candidate={candidate} reload={reload} />;
  }
  if (!plan || !validatedReview(candidate, candidate.review) || plan.review_id !== candidate.review.review_id ||
      plan.decision_id !== candidate.decision_id || plan.candidate_lineage_id !== candidate.candidate_lineage_id ||
      plan.decision_value_digest !== candidate.decision_value_digest || !sha256(plan.plan_digest) ||
      !nonempty(plan.execution_plan_id) || plan.plan_state !== 'planned' || typeof plan.expired !== 'boolean') {
    return <p>لا توجد خطة موثقة متاحة لهذه النسخة.</p>;
  }
  const grant = plan.authorization;
  const matches = grant && grant.execution_plan_id === plan.execution_plan_id && grant.state === 'authorized' &&
    [grant.dispatch_authorization_id, grant.policy_version, grant.weather_snapshot_id, grant.resource_snapshot_id].every(nonempty) &&
    Number.isFinite(Date.parse(grant.authorized_at));
  const expired = plan.expired || (plan.planned_end !== null && !(Date.parse(plan.planned_end) > Date.now()));
  return <section className="space-y-1 rounded-lg border p-2 text-sm" aria-label="سجل خطة القرار">
    <p>الخطة {plan.execution_plan_id} · المراجعة {plan.review_id} · {plan.operation_type}</p>
    {expired ? <p>انتهت نافذة الخطة أو تعذّر إثباتها.</p> :
      plan.planned_end && <p>نهاية نافذة الخطة {new Date(plan.planned_end).toLocaleString('ar')}</p>}
    {grant === null ? <p>لم يُسجّل تفويض إرسال لهذه الخطة.</p> :
      matches && grant ? <>
        <p>تفويض مسجّل {grant.dispatch_authorization_id} · {new Date(grant.authorized_at).toLocaleString('ar')}</p>
        <p>السياسة {grant.policy_version} · لقطة الطقس {grant.weather_snapshot_id} · لقطة الموارد {grant.resource_snapshot_id}</p>
        <DeliveryHistory requests={grant.requests} grant={grant.dispatch_authorization_id} />
      </> : <p>تعذّر إثبات ارتباط التفويض بالخطة.</p>}
    {reload && (plan.dispatch_evidence || grant?.requests?.length) && (grant === null || matches) && <PlanActions
      key={JSON.stringify([plan.plan_digest, grant?.dispatch_authorization_id, grant?.requests])}
      plan={plan}
      field={candidate.field_id ?? ''} reviewer={candidate.review.reviewed_by} reload={reload} />}
    <p>يعرض السجل ما حُفظ وقت القراءة. التفويض وحده لا يثبت صلاحية التشغيل الآن أو إنشاء طلب تنفيذ.</p>
  </section>;
}

function FieldHistory() {
  const session = useAuthSessionQueryIdentity();
  const scope = getAuthScope();
  const fields = useSelectedField({ autoSelect: false });
  const [notice, report] = useState('');
  const [picked, choose] = useState('');
  const [selected, select] = useState('');
  const field = fields.options.some(f => f.id === picked) ? picked : '';
  const seasons = useSeasons(field || undefined);
  const options = (seasons.data ?? []).filter(s => s.field_id === field);
  const season = options.some(s => s.season_id === selected) ? selected : '';
  const ready = Boolean(field && season && scope && session);
  const history = useQuery({
    queryKey: ['decision-review-queue', 'history', session, field, season], enabled: ready, retry: false,
    queryFn: () => loadIrrigationCandidates(field, season, scope!), staleTime: 0, gcTime: 0,
  });
  const approved = history.data?.filter(c => c.review_state === 'approved') ?? [];
  return <div className="grid gap-3 py-3">
    <label>حقل الخطة <select value={field} onChange={e => { choose(e.target.value); select(''); report(''); }}>
      <option value="">اختر الحقل</option>
      {fields.options.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
    </select></label>
    <label>موسم الخطة <select disabled={!field} value={season} onChange={e => { select(e.target.value); report(''); }}>
      <option value="">اختر الموسم</option>
      {options.map(s => <option key={s.season_id} value={s.season_id}>{s.crops.join('، ')} · {s.sowing_date || s.season_id}</option>)}
    </select></label>
    {(fields.isError || seasons.isError) && <p role="alert">تعذّرت قراءة الحقول أو المواسم.</p>}
    {ready && <>
      <button type="button" disabled={history.isFetching} onClick={() => history.refetch()}>تحديث سجل الخطط</button>
      {!history.isFetching && notice && <p role="status">{notice}</p>}
      {history.isFetching ? <p>جارٍ استعادة السجلات…</p> : history.isError ?
        <p role="alert">تعذّر التحقق من الخطط والتفويضات المحفوظة.</p> :
        approved.length ? approved.map(candidate => <article key={candidate.decision_id}>
          <p>قرار {candidate.decision_id}</p><PlanRecord candidate={candidate} reload={(uncertain, refused) => {
            report(refused ?? (uncertain ? 'لم يتأكد رد الحفظ. راجع الحالة المسجّلة قبل إعادة المحاولة.' : ''));
            return history.refetch();
          }} />
        </article>) : <p>لا قرارات معتمدة ضمن هذه الصفحة.</p>}
    </>}
  </div>;
}

export default function DecisionPlanHistory() {
  const [open, toggle] = useState(false);
  return <section className="space-y-2 rounded-xl border p-3">
    <p>الاعتماد أو الرفض يحفظ قرار المراجعة فقط. يتيح السجل للمخوّلين إنشاء خطة ري ثم تفويض الإرسال وطلب مهمة بشرية بخطوات منفصلة. لا تُشغّل هذه الإجراءات أي معدّة.</p>
    <button type="button" aria-expanded={open} onClick={() => toggle(!open)}>سجل خطط الري وتفويضات الإرسال</button>
    {open && <FieldHistory />}
  </section>;
}
