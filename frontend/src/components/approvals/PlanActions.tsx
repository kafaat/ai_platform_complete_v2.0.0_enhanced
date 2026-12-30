import { useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches } from '../../lib/inspectionSession';
import { refusalOf } from '../../lib/decisionRefusal';
import type { IrrigationWorkflowCandidate, PlanHistory } from '../../services/api/decisionPlanHistory';
import { planReviewedTask, reviewedTask, attributeOutcome, verifiedLabel, authorizeReviewedPlan, canOperate, currentRefs, humanTarget, requestHumanTask, terminal, verifyDelivery } from '../../services/api/planActions';

/** ``refused``: سبب رفضٍ معروف، تعرضه الصفحة لأنّ إعادة القراءة تستبدل هذا الجزء. */
export type Reload = (uncertain: boolean, refused?: string) => Promise<unknown>;

export function PlanActions({ plan, reviewer, reload, field }: {
  field: string; plan: PlanHistory; reviewer: string; reload: Reload;
}) {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  const lock = useRef(false);
  const [pending, wait] = useState(false);
  const [reason, setReason] = useState('');
  const [uncertain, warn] = useState(false);
  if (!context || !canOperate(context)) return null;
  const ctx = context;
  const refs = currentRefs(plan);

  async function save(send: () => Promise<void>) {
    if (lock.current) return;
    lock.current = true;
    wait(true);
    let unknown = false;
    let refused: string | undefined;
    try {
      await send();
    } catch (error) {
      refused = refusalOf(error);
      unknown = !refused;
      warn(unknown);
    } finally {
      // The authoritative read replaces this view, even after a lost response.
      if (inspectionSessionMatches(ctx)) await reload(unknown, refused);
    }
  }

  if (uncertain) return <p role="alert">لم يتأكد الحفظ. حدّث السجل قبل أي محاولة أخرى.</p>;
  if (plan.authorization) {
    const target = humanTarget(plan);
    const requests = plan.authorization.requests;
    if (!Array.isArray(requests)) return null;
    return <div className="space-y-3">
      {target && field && <button type="button" disabled={pending} className="rounded border p-2"
        onClick={() => save(() => requestHumanTask(ctx, plan, field))}>طلب مهمة بشرية من {target}</button>}
      {requests.filter(r => terminal(plan, r) && r.verified_outcome_id === null).map(r =>
        <form key={r.execution_request_id} className="grid gap-2 rounded border p-3" onSubmit={e => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          void save(() => verifyDelivery(ctx, plan, r, data));
        }}>
          <p>تحقّق ميداني للطلب {r.execution_request_id} · الإيصال {r.receipt_id}</p>
          <label>نتيجة الرصد <select required name="state" defaultValue="">
            <option value="">اختر النتيجة</option>
            {r.request_state === 'accepted' && r.target_type === 'task' && <option value="verified_success">نجاح متحقّق</option>}
            <option value="verified_failure">فشل متحقّق</option>
          </select></label>
          <label>مرجع لقطة الدليل <input required name="snapshot" pattern=".*\S.*" /></label>
          <p>يجب أن يسجّل القياس شخص مستقل عن مقدّم الطلب.</p>
          <label>القياس <input required name="measurement" pattern=".*\S.*" maxLength={200} /></label>
          <label>القيمة المرصودة <input required name="observed_value" type="number" step="any" /></label>
          <label>وحدة القياس <input required name="unit" pattern=".*\S.*" maxLength={200} /></label>
          <button disabled={pending} type="submit">تثبيت النتيجة الميدانية</button>
        </form>)}
      {requests.filter(r => verifiedLabel(plan, r)).map(r =>
        <form key={r.execution_request_id} className="grid gap-2 rounded border p-3" onSubmit={e => {
          e.preventDefault();
          const model = String(new FormData(e.currentTarget).get('model') ?? '').trim();
          void save(() => attributeOutcome(ctx, plan, r, model));
        }}>
          <p>إسناد النتيجة {r.verified_outcome_id} · دليل {r.evidence_snapshot_id}</p>
          <label>مرجع نموذج التعلّم <input name="model" required pattern=".*\S.*" /></label>
          <button disabled={pending} type="submit">إسناد النتيجة دون تدريب</button>
        </form>)}
    </div>;
  }
  if (String(ctx.session[1]) === reviewer) return null;
  if (!refs) return <p>لا تتوفر سياسة إرسال ولقطات سارية لهذه النسخة.</p>;
  return <div className="space-y-2 rounded border p-3">
    <p>سياسة الإرسال {refs.policy_version} · الطقس {refs.weather_snapshot_id} · الموارد {refs.resource_snapshot_id}</p>
    <p>تنتهي صلاحية الدليل في {new Date(refs.valid_until).toLocaleString('ar')}</p>
    <label className="block">سبب تفويض هذه الخطة
      <input required maxLength={2000} disabled={pending} value={reason} onChange={e => setReason(e.target.value)} />
    </label>
    <button type="button" className="rounded border px-3 py-2" disabled={pending || !reason.trim()}
      onClick={() => save(() => authorizeReviewedPlan(ctx, plan, reason))}>حفظ التفويض فقط</button>
  </div>;
}

export function TaskPlanning({candidate, reload}: {
  candidate: IrrigationWorkflowCandidate; reload: Reload;
}) {
  const ctx = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  const locked = useRef(false);
  const [pending, wait] = useState(false);
  const proof = reviewedTask(candidate);
  if (!ctx || !canOperate(ctx) || !proof) return <p>لا توجد خطة موثقة متاحة لهذه النسخة.</p>;
  return <section className="space-y-1 break-all">
    <p>مهمة بشرية إلى {proof.target} · تنتهي {new Date(proof.end).toLocaleString('ar')}</p>
    <p>سياسة الري {proof.policy} · لقطة الطقس {proof.weather} · لقطة الموارد {proof.resource}</p>
    <button type="button" disabled={pending} className="rounded border p-2" onClick={async () => {
      if (locked.current) return;
      locked.current = true;
      wait(true);
      let uncertain = false;
      try { await planReviewedTask(ctx, candidate); } catch { uncertain = true; }
      if (inspectionSessionMatches(ctx)) await reload(uncertain);
    }}>إنشاء خطة مهمة بشرية فقط</button>
  </section>;
}
