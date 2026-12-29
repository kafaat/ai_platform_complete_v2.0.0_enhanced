import { useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches } from '../../lib/inspectionSession';
import type { PlanHistory } from '../../services/api/decisionPlanHistory';
import { authorizeReviewedPlan, canOperate, currentRefs } from '../../services/api/planActions';

export function PlanActions({ plan, reviewer, reload }: {
  plan: PlanHistory; reviewer: string; reload: () => Promise<unknown>;
}) {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  const lock = useRef(false);
  const [pending, wait] = useState(false);
  const [uncertain, warn] = useState(false);
  if (!context || !canOperate(context)) return null;
  const ctx = context;
  const refs = currentRefs(plan);

  async function save(send: () => Promise<void>) {
    if (lock.current) return;
    lock.current = true;
    wait(true);
    try {
      await send();
    } catch {
      warn(true);
    } finally {
      // The authoritative read replaces this view, even after a lost response.
      if (inspectionSessionMatches(ctx)) await reload();
    }
  }

  if (uncertain) return <p role="alert">لم يتأكد الحفظ. حدّث السجل قبل أي محاولة أخرى.</p>;
  if (plan.authorization !== null || String(ctx.session[1]) === reviewer) return null;
  if (!refs) return <p>لا تتوفر سياسة إرسال ولقطات سارية لهذه النسخة.</p>;
  return <div className="space-y-2 rounded border p-3">
    <p>سياسة الإرسال {refs.policy_version} · الطقس {refs.weather_snapshot_id} · الموارد {refs.resource_snapshot_id}</p>
    <p>تنتهي صلاحية الدليل في {new Date(refs.valid_until).toLocaleString('ar')}</p>
    <button type="button" className="rounded border px-3 py-2" disabled={pending}
      onClick={() => save(() => authorizeReviewedPlan(ctx, plan))}>حفظ التفويض فقط</button>
  </div>;
}
