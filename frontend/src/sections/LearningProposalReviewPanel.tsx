import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { readProposals, reviewProposal, type Proposal, type Review } from '../services/api/learningProposalReview';

export default function LearningProposalReviewPanel() {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  if (!context || normalizeRole(context.session[2]) !== 'owner') return null;
  return <Reviews key={JSON.stringify(context.session)} context={context} />;
}

function Reviews({ context }: { context: InspectionScope }) {
  const [open, toggle] = useState(false);
  const [busy, sending] = useState(false);
  const [message, report] = useState('');
  const [record, show] = useState<Proposal>();
  const pending = useQuery({
    queryKey: ['pending-learning-proposals', context.session], enabled: open, gcTime: 0, retry: false,
    queryFn: () => readProposals(context),
  });
  async function save(proposal: Proposal, decision: Review, reason: string) {
    if (busy) return;
    sending(true);
    show(undefined);
    report('');
    let refused = false;
    try {
      await reviewProposal(context, proposal, decision, reason);
    } catch {
      // A competing reviewer may have decided, or the reply may have been lost.
      refused = true;
    }
    try {
      const [latest] = await readProposals(context, proposal);
      const receipt = latest.review_receipt;
      if (receipt?.event_id && receipt.applied === false && receipt.reason?.trim() &&
          latest.reviewed_by && latest.reviewed_at &&
          ((receipt.decision === 'accept' && latest.status === 'approved') ||
           (receipt.decision === 'reject' && latest.status === 'rejected'))) {
        show(latest);
        if (refused || receipt.decision !== decision) report('استعدنا القرار المسجّل من الخادم بعد تعذّر تأكيد طلبك.');
      } else {
        report('لم يثبت إيصال المراجعة. راجع الحالة الحالية قبل المحاولة.');
      }
    } catch {
      report('تعذّر التحقق من القرار المحفوظ. لم يُعَد إرسال الطلب.');
    } finally {
      await pending.refetch();
      sending(false);
    }
  }
  return <section className="space-y-3 rounded-xl border p-4">
    <button type="button" aria-expanded={open} onClick={() => toggle(!open)}>مراجعة مقترحات التعلّم</button>
    {open && <>
      <p>تسجّل المراجعة قراراً وسببه فقط. لا تفعّل نموذجاً ولا تعدّل إعدادات الري.</p>
      <button type="button" disabled={busy || pending.isFetching} onClick={() => pending.refetch()}>تحديث المقترحات</button>
      {message && <p role="status">{message}</p>}
      {record?.review_receipt && <article className="rounded border p-3">
        <h3>إيصال المراجعة {record.review_receipt.event_id}</h3>
        <p>{record.proposal_id} · {record.status === 'approved' ? 'مقبول' : 'مرفوض'} · {record.review_receipt.reason}</p>
        <p>المراجع {record.reviewed_by} · {new Date(record.reviewed_at!).toLocaleString('ar')}</p>
      </article>}
      {pending.isError ? <p role="alert">تعذّرت قراءة قائمة المراجعة.</p> :
        pending.isFetching ? <p>جارٍ تحديث القائمة…</p> :
        !pending.data?.length ? <p>لا توجد مقترحات معلّقة.</p> :
        pending.data.map(p => <article key={p.kind + p.proposal_id + p.digest} className="space-y-2 rounded border p-3">
          <h3>{p.kind === 'irrigation' ? 'مقترح ري' : 'ترقية نموذج'} · {p.proposal_id}</h3>
          <p>الموسم {p.season_id} · {p.field_id || p.task} · {p.status}</p>
          <p className="break-all">بصمة المقترح {p.digest}</p>
          {p.evidence?.pool_digest && <p className="break-all">بصمة مجموعة الدليل {p.evidence.pool_digest}</p>}
          <details><summary>مصدر الدليل والتغييرات المقترحة</summary>
            <pre dir="ltr" className="max-h-56 overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(
              p.evidence ?? { source: p.source_lineage, changes: p.proposed_parameter_changes }, null, 2,
            )}</pre>
          </details>
          <form onSubmit={e => {
            e.preventDefault();
            const data = new FormData(e.currentTarget);
            const reason = String(data.get('reason') ?? '').trim();
            const decision = data.get('decision');
            if (!reason || (decision !== 'accept' && decision !== 'reject')) return report('اختر القرار واكتب سبباً واضحاً.');
            void save(p, decision, reason);
          }}>
            <fieldset disabled={busy} className="grid gap-2">
              <label>قرار المراجع <select name="decision" required defaultValue="">
                <option value="">اختر القرار</option>
                {p.status === 'review_ready' && <option value="accept">قبول</option>}
                <option value="reject">رفض</option>
              </select></label>
              <label>سبب القرار<textarea className="block w-full rounded border p-2" name="reason" required maxLength={2000} /></label>
              <button className="rounded border px-3 py-2">تسجيل المراجعة</button>
            </fieldset>
          </form>
        </article>)}
    </>}
  </section>;
}
