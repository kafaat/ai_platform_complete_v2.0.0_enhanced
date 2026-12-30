import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { getAuthScope } from '../lib/authStorage';
import {
  proposalLimit, readGovernedProposals, recordProposalReview,
  type PendingStatus, type ProposalKind, type ProposalScope, type ProposalSummary,
  type ReviewDecision, type ReviewResult,
} from '../services/api/governedLearning';

const statusDescription: Record<PendingStatus, string> = {
  blocked: 'محجوب', monitor: 'قيد الرصد', review_ready: 'جاهز للمراجعة',
};
const origin: Record<ProposalKind, string> = {
  model_promotion: 'ترقية نموذج · سجل مرشّحات التعلّم',
  irrigation: 'تعديل الريّ · سجل تعلّم الريّ',
};
const reviewMessages: Record<ReviewResult, string> = {
  recorded: 'سُجّلت المراجعة دون تطبيق أي تغيير.',
  replay: 'هذه المراجعة مسجّلة سابقاً. لم تُسجّل مراجعة ثانية.',
  invalid: 'تعذّر قبول القرار أو السبب. حدّث القائمة قبل المراجعة.',
  denied: 'لا تملك صلاحية مراجعة المقترحات.',
  stale: 'تغيّر المقترح أو حُسمت مراجعته. حدّث القائمة قبل المتابعة.',
  unavailable: 'تعذّر التحقق من أحدث نسخة. لم يُرسل القرار.',
  unconfirmed: 'لم يتأكد تسجيل المراجعة. تحقّق من السجل قبل إعادة المحاولة.',
};

function ReviewForm({ item, onSubmit }: {
  item: ProposalSummary;
  onSubmit: (decision: ReviewDecision, reason: string) => void;
}) {
  const [decision, setDecision] = useState<ReviewDecision | ''>('');
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  return (
    <form className="mt-2 grid gap-2" onSubmit={event => {
      event.preventDefault();
      if (confirmed && decision && reason.trim()) onSubmit(decision, reason);
    }}>
      <p className="text-xs">بصمة النسخة · <bdi className="break-all">{item.digest}</bdi></p>
      {item.pool && <p className="text-xs">بصمة عيّنة المقارنة · <bdi className="break-all">{item.pool}</bdi></p>}
      <label>قرار المراجعة
        <select value={decision} required className="mx-2 bg-sahool-surface" onChange={e => {
          setConfirmed(false);
          setDecision(e.target.value as ReviewDecision | '');
        }}>
          <option value="">اختر القرار</option>
          {item.status === 'review_ready' && <option value="accept">قبول المقترح</option>}
          <option value="reject">رفض المقترح</option>
        </select>
      </label>
      <label>سبب القرار
        <textarea required maxLength={2000} value={reason} className="block w-full rounded border bg-transparent p-2"
          onChange={e => { setConfirmed(false); setReason(e.target.value); }} />
      </label>
      <label className="flex gap-2">
        <input type="checkbox" checked={confirmed} disabled={!decision || !reason.trim()}
          onChange={e => setConfirmed(e.target.checked)} />
        راجعت دليل هذه النسخة وأؤكد تسجيل القرار فقط
      </label>
      <button type="submit" disabled={!confirmed || !decision || !reason.trim()}
        className="justify-self-start rounded bg-emerald-700 px-3 py-1 text-white disabled:opacity-50">
        تسجيل قرار المراجعة
      </button>
    </form>
  );
}

interface PanelProps {
  scope: ProposalScope;
  session: string;
  review: boolean;
}

function PendingProposals({ scope, session, review }: PanelProps) {
  const [chosen, setChosen] = useState<string>();
  const [receipt, setReceipt] = useState<ReviewResult | 'sending'>();
  const pending = useRef<AbortController | null>(null);
  useEffect(() => {
    // Abort synchronously even for A → B → A within a single React render.
    const unsubscribe = useAuthStore.subscribe((current, prior) => {
      if (current.token !== prior.token || current.tenantId !== prior.tenantId ||
          current.user?.id !== prior.user?.id || current.user?.role !== 'owner' ||
          !current.isAuthenticated || current.isDemoMode) pending.current?.abort();
    });
    return () => { unsubscribe(); pending.current?.abort(); };
  }, []);
  const result = useQuery({
    queryKey: ['pending-governed-proposals', session],
    queryFn: ({ signal }) => readGovernedProposals(scope, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const { data } = result;
  async function submit(item: ProposalSummary, decision: ReviewDecision, reason: string) {
    if (!review || receipt || pending.current || chosen !== item.reference) return;
    const request = new AbortController();
    pending.current = request;
    setChosen(undefined);
    setReceipt('sending');
    const outcome = await recordProposalReview(scope, item, decision, reason, request.signal);
    if (request.signal.aborted || pending.current !== request) return;
    setReceipt(outcome);
    pending.current = null;
  }
  return (
    <div className="space-y-3 mt-3 text-sm">
      <div className="flex flex-wrap justify-between gap-2">
        <p>حتى {proposalLimit} مقترحاً بانتظار الحسم. لا يُفعّل العرض أو تسجيل المراجعة نموذجاً ولا يغيّر إعدادات الريّ.</p>
        <button type="button" className="rounded border border-slate-600 px-3 py-1"
          disabled={result.isFetching || receipt === 'sending'} onClick={() => {
            setChosen(undefined);
            setReceipt(undefined);
            void result.refetch();
          }}>تحديث المقترحات</button>
      </div>
      {receipt ? <p role={['recorded', 'replay', 'sending'].includes(receipt) ? 'status' : 'alert'}>
          {receipt === 'sending' ? 'جارٍ التحقق من النسخة وتسجيل المراجعة…' : reviewMessages[receipt]}
        </p>
        : result.isFetching || result.isPlaceholderData ? <p role="status">جارٍ جلب المقترحات…</p>
        : result.isError || !data || data.state === 'unavailable' ? <p role="alert">خدمة المقترحات غير متاحة حالياً.</p>
        : data.state === 'denied' ? <p role="alert">لا تملك صلاحية الاطّلاع على المقترحات.</p>
        : data.state === 'unverified' ? <p role="alert">تعذّر التحقق من نطاق المقترحات أو حالة مراجعتها.</p>
        : data.state === 'available' && (data.items.length === 0
          ? <p role="status">لا توجد مقترحات بانتظار المراجعة.</p>
          : <ul className="max-h-96 overflow-auto">
              {data.items.map(item => (
                <li key={item.digest + item.reference} className="border-t border-slate-700 py-2 space-y-1">
                  <div className="flex flex-wrap justify-between gap-2">
                    <span>{origin[item.kind]}</span>
                    <strong>{statusDescription[item.status]}</strong>
                  </div>
                  <p className="text-xs text-sahool-muted">
                    مرجع المقترح · <bdi>{item.reference}</bdi> · تاريخ التسجيل بالتوقيت العالمي ·{' '}
                    <time dateTime={item.created} dir="ltr">{item.created.slice(0, 10)}</time>
                  </p>
                  {item.outcomes !== null && <p>نتائج العيّنة · {item.outcomes}</p>}
                  {item.independentUnits !== null && <p>وحدات المزرعة والموسم المستقلة · {item.independentUnits}</p>}
                  {item.changes !== null && <p>عدد التغييرات المقترحة · {item.changes}</p>}
                  {review && <>
                    <button type="button" aria-expanded={chosen === item.reference}
                      className="rounded border border-slate-600 px-2 py-1"
                      onClick={() => setChosen(chosen === item.reference ? undefined : item.reference)}>
                      مراجعة {item.reference}
                    </button>
                    {chosen === item.reference && <ReviewForm item={item}
                      onSubmit={(decision, reason) => void submit(item, decision, reason)} />}
                  </>}
                </li>
              ))}
            </ul>)}
    </div>
  );
}

function ProposalDisclosure(props: PanelProps) {
  const [open, setOpen] = useState(false);
  return (
    <section aria-label="مقترحات التعلّم المعلّقة" className="rounded-xl border border-slate-700 p-4">
      <button type="button" className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)}>
        مقترحات التعلّم المعلّقة
      </button>
      {open && <PendingProposals {...props} />}
    </section>
  );
}

export default function GovernedLearningPanel({ review = false }: { review?: boolean }) {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(state => state.user);
  // DECISION_MODEL_ACTIVATION_APPROVE is more restrictive than dashboard access.
  if (!identity?.[0] || identity[2] !== 'owner' || user?.tenant_id !== identity[0]) return null;
  const tenant = identity[0], actor = String(identity[1]);
  const authScope = JSON.stringify([tenant, actor]);
  if (getAuthScope() !== authScope) return null;
  const session = JSON.stringify(identity);
  return <ProposalDisclosure key={session} scope={{tenant, actor, authScope}} session={session}
    review={review && user.id != null} />;
}
