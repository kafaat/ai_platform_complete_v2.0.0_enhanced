import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { getAuthScope } from '../lib/authStorage';
import type { DispatchDecision } from '../lib/decisionRuntime';
import { httpStatusOf } from '../lib/decisionDeep';
import {
  claimHandoff, readExecutionReviews, recordExecutionReview, snapshot, type ExecutionRow, type Operation,
  type Operator, type Receipt, type ReviewQueue,
} from '../services/api/decisionOperations';

const button = 'rounded border border-slate-500 px-3 py-1 disabled:opacity-50';
const input = 'mt-1 block w-full rounded border border-slate-500 bg-sahool-surface p-2';

/** من طلب التنفيذ لا يوثّق نتيجته، ومن اعتمد القرار لا يفوّض إرساله: تُقال قبل المحاولة وعند الرفض. */
const INDEPENDENCE = {
  verify: 'أنت من طلب هذا التنفيذ، ولا يوثّق أحد نتيجة طلبه بنفسه. اطلب من مالك أو مدير آخر في منشأتك أن يتحقّق منها.',
  authorize: 'أنت من اعتمد هذا القرار، ولا يفوّض أحد إرسال ما اعتمده بنفسه. اطلب من مالك أو مدير آخر في منشأتك أن يفوّضه.',
};
const REFUSED = new Map<unknown, string>([
  ['independent_verifier_required', INDEPENDENCE.verify],
  ['separation_of_duties_violation', INDEPENDENCE.authorize],
]);

/** سبب خدمة القرار كما هو: المنصّة تعيد جوابها كاملًا داخل detail. */
function refusalOf(error: unknown): string | undefined {
  let detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (detail && typeof detail === 'object') detail = (detail as { detail?: unknown }).detail;
  return REFUSED.get(detail);
}

function useOperator() {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(s => s.user);
  if (!identity?.[0] || !['owner', 'manager'].includes(identity[2] ?? '')
    || user?.tenant_id !== identity[0] || user.id == null) return null;
  const tenant = identity[0], actor = String(user.id);
  const authScope = JSON.stringify([tenant, actor]);
  return authScope === getAuthScope() ? { tenant, actor, authScope, revision: JSON.stringify(identity) } : null;
}

function useOperation() {
  const pending = useRef<AbortController | null>(null);
  const [receipt, setReceipt] = useState<Receipt | string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const unsubscribe = useAuthStore.subscribe((current, previous) => {
      if (current.token !== previous.token || current.tenantId !== previous.tenantId
        || current.user?.id !== previous.user?.id || current.user?.role !== previous.user?.role
        || !current.isAuthenticated || current.isDemoMode) pending.current?.abort();
    });
    return () => { unsubscribe(); pending.current?.abort(); };
  }, []);

  async function send(run: (signal: AbortSignal) => Promise<Receipt>) {
    if (pending.current || receipt) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    try {
      const saved = await run(controller.signal);
      if (!controller.signal.aborted) setReceipt(saved);
    } catch (error) {
      const status = httpStatusOf(error);
      if (!controller.signal.aborted) setReceipt(refusalOf(error)
        ?? (status === 403 || status === 401 ? 'الصلاحية غير متاحة. تحقّق من هوية المراجع.'
          : status === 409 || status === 404 ? 'تعذّر اعتماد الاختيار. حدّث القائمة وراجع السجل.'
          : status === 422 ? 'رُفضت البيانات. تحقّق من مراجع الأدلة.'
          : 'تعذّر تأكيد الحفظ. راجع السجل قبل اتخاذ إجراء آخر.'));
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  const message = receipt && (typeof receipt === 'string' ? <p role="alert">{receipt}</p>
    : <p role="status">{receipt.replay ? 'سجل سابق. ' : ''}{receipt.message} <bdi>{receipt.reference}</bdi></p>);
  return { busy, message, send, reset: () => setReceipt(null) };
}

function ReviewForm({ row, workflow, busy, submit }: {
  row: ExecutionRow; workflow: ReviewQueue; busy: boolean; submit: (op: Operation) => void;
}) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [confirmed, setConfirmed] = useState(false);
  const authorize = workflow === 'authorization', attribute = !!row.outcome_id;
  if (!attribute && !row.independent) return <p role="note">{INDEPENDENCE[authorize ? 'authorize' : 'verify']}</p>;
  const set = (name: string, value: string) => {
    setValues(previous => ({ ...previous, [name]: value }));
    setConfirmed(false);
  };
  const value = (name: string) => values[name]?.trim() ?? '';
  const field = (name: string, title: string, numeric = false) => (
    <label>{title}
      <input className={input} maxLength={name === 'reason' ? 1000 : 200} required={name !== 'features'}
        type={numeric ? 'number' : 'text'} step={numeric ? 'any' : undefined}
        value={values[name] ?? ''} onChange={e => set(name, e.target.value)} />
    </label>
  );
  const successAllowed = row.target_type === 'task' && row.receipt_status === 'accepted';
  const op: Operation = authorize
    ? { type: 'authorize', weather: value('weather'), resources: value('resources'), reason: value('reason') }
    : attribute ? { type: 'attribute', model: value('model'), features: value('features') }
      : { type: 'verify', evidence: value('evidence'), success: value('verdict') === 'success',
        measurement: value('measurement'), value: Number(value('value')), unit: value('unit') };
  const ready = op.type === 'authorize' ? snapshot(op.weather) && snapshot(op.resources) && !!op.reason
    : op.type === 'attribute' ? !!op.model
      : !!value('verdict') && (!op.success || successAllowed) && snapshot(op.evidence)
        && !!op.measurement && !!op.unit && !!value('value') && Number.isFinite(op.value);
  const action = authorize ? 'تسجيل تفويض الإرسال' : attribute ? 'إسناد النتيجة للتعلّم' : 'توثيق النتيجة';
  return <form className="space-y-2" onSubmit={e => {
    e.preventDefault();
    if (ready && confirmed && !busy) submit(op);
  }}>
    <fieldset className="grid gap-2 md:grid-cols-2" disabled={busy}>
      {authorize ? <>
        <p className="md:col-span-2 break-all">سياسة المراجعة · <bdi>{row.policy_version}</bdi> · بصمة الخطة · <bdi>{row.plan_digest}</bdi></p>
        {field('weather', 'مرجع لقطة الطقس')}{field('resources', 'مرجع لقطة الموارد')}
        {field('reason', 'سبب التفويض')}
      </> : attribute ? <>
        <p className="md:col-span-2">النتيجة الموثّقة · {row.success ? 'نجاح' : 'إخفاق'} · <bdi>{row.outcome_id}</bdi>
          {' · '}الدليل · <bdi>{row.evidence_snapshot_id}</bdi></p>
        {field('model', 'معرّف النموذج')}{field('features', 'مجموعة الخصائص (اختياري)')}
      </> : <>
        <label>حكم التحقق
          <select className={input} value={value('verdict')} onChange={e => set('verdict', e.target.value)}>
            <option value="">اختر النتيجة</option>
            {successAllowed && <option value="success">نجاح موثّق</option>}
            <option value="failure">إخفاق موثّق</option>
          </select>
        </label>
        {!successAllowed && <p>لا يكفي إيصال الجهاز أو الفشل لإثبات النجاح.</p>}
        {field('evidence', 'مرجع الدليل المستقل')}{field('measurement', 'اسم القياس الفعلي')}
        {field('value', 'القيمة المرصودة', true)}{field('unit', 'وحدة القياس')}
      </>}
      <label className="md:col-span-2 flex gap-2">
        <input type="checkbox" checked={confirmed} disabled={!ready} onChange={e => setConfirmed(e.target.checked)} />
        راجعت الحقل والسجل وأؤكد {action} فقط
      </label>
      <button className={button} disabled={!ready || !confirmed} type="submit">{busy ? 'جارٍ الحفظ…' : action}</button>
    </fieldset>
  </form>;
}

function ReviewList({ operator, workflow }: { operator: Operator & {revision: string}; workflow: ReviewQueue }) {
  const [selected, select] = useState('');
  const { send, busy, message, reset } = useOperation();
  const query = useQuery({
    queryKey: ['decision-review-queue', operator.revision, workflow],
    queryFn: ({ signal }) => readExecutionReviews(operator, workflow, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  return <div className="mt-3 space-y-2">
    <button type="button" className={button} disabled={busy || query.isFetching}
      onClick={() => { reset(); select(''); void query.refetch(); }}>تحديث القائمة</button>
    {message}
    {query.isFetching ? <p>جارٍ قراءة السجلات…</p>
      : query.isError || !query.data ? <p role="alert">تعذّرت قراءة السجلات الموثوقة.</p> : <>
        {query.data.incomplete && <p>قد لا يشمل العرض كل السجلات. بعض البيانات غير مكتملة أو خارج نافذة القراءة.</p>}
        {!query.data.items.length && <p>لا سجلات مؤهلة ضمن العرض الحالي.</p>}
        {!message && query.data.items.map(row => {
          const id = row.execution_request_id ?? row.execution_plan_id;
          return <article key={id} className="rounded border border-slate-600 p-3 space-y-2 break-words">
            <p>الحقل · <bdi>{row.field_id}</bdi> · الموسم · <bdi>{row.season_id ?? 'غير مسجّل'}</bdi> · العملية · <bdi>{row.operation_type}</bdi></p>
            <p>القرار · <bdi>{row.decision_id}</bdi> · الخطة · <bdi>{row.execution_plan_id}</bdi></p>
            {workflow === 'authorization' && <p>المناطق المستهدفة · {Number.isSafeInteger(row.zone_count) ? row.zone_count : 'غير محدّد'}
              {' · '}الموارد المطلوبة · {Number.isSafeInteger(row.resource_count) ? row.resource_count : 'غير محدّد'}</p>}
            {row.planned_start && <p>بداية نافذة الخطة · <bdi>{row.planned_start}</bdi></p>}
            {row.observation && <p>القياس الفعلي · <bdi>{row.observation.measurement}</bdi> · <bdi>{row.observation.value} {row.observation.unit}</bdi></p>}
            {row.planned_end && <p>نهاية نافذة الخطة · <bdi>{row.planned_end}</bdi></p>}
            {row.receipt_id && <p>طلب · <bdi>{id}</bdi> · إيصال · <bdi>{row.receipt_id}</bdi> · {row.receipt_status === 'accepted' ? 'مقبول' : 'فشل التسليم'}</p>}
            <button type="button" className={button} disabled={busy} aria-expanded={selected === id}
              onClick={() => select(selected === id ? '' : id)}>{row.outcome_id ? 'مراجعة الإسناد' : 'مراجعة'} <bdi>{id}</bdi></button>
            {selected === id && <ReviewForm key={JSON.stringify(row)} row={row} busy={busy} workflow={workflow}
              submit={op => void send(signal => recordExecutionReview(operator, row, op, signal))} />}
          </article>;
        })}
      </>}
  </div>;
}

function Disclosure({ operator, workflow }: { operator: Operator & {revision: string}; workflow: ReviewQueue }) {
  const [open, setOpen] = useState(false);
  const title = workflow === 'authorization' ? 'تفويض خطط التنفيذ المعتمدة' : 'التحقق المستقل وإسناد النتائج';
  return <section aria-label={title} className="rounded-xl border border-slate-600 p-4 text-sm">
    <button type="button" className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)}>{title}</button>
    {open && <>
      <p className="mt-2">{workflow === 'authorization'
        ? 'تسجيل التفويض منفصل عن إنشاء طلب التنفيذ أو تشغيل جهاز.'
        : 'قبول التسليم لا يثبت التنفيذ. يتطلب التحقق قياسًا مستقلًا والإسناد لا يفعّل نموذجًا.'}</p>
      <ReviewList operator={operator} workflow={workflow} />
    </>}
  </section>;
}

export function ExecutionReviewPanel({ workflow }: { workflow: ReviewQueue }) {
  const operator = useOperator();
  return operator ? <Disclosure key={operator.revision} operator={operator} workflow={workflow} /> : null;
}

function notificationKey(row: DispatchDecision) {
  return JSON.stringify([row.decision_id, row.field_id, row.action_type, row.risk_level, row.reason_ar, row.created_at]);
}

export function DispatchHandoff({ rows, refresh }: { rows: DispatchDecision[]; refresh: () => void }) {
  const operator = useOperator();
  const [choice, select] = useState('');
  const { send, busy, message, reset } = useOperation();
  const eligible = rows.filter(row => row.state === 'ready' && row.exec_status === 'queued'
    && row.field_id && row.approvals_collected >= row.required_approvals);
  const selected = eligible.find(row => notificationKey(row) === choice);
  if (!operator || (!eligible.length && !message)) return null;
  return <div className="space-y-2 my-2 text-xs">
    {message ? <>{message}<button className={button} type="button" onClick={() => { reset(); select(''); refresh(); }}>تحديث الطابور</button></> : <>
      <label>متابعة إشعار يدوي واحد
        <select className={input} value={choice} disabled={busy} onChange={e => select(e.target.value)}>
          <option value="">اختر إشعارًا</option>
          {eligible.map(item => <option value={notificationKey(item)} key={item.decision_id}>
            {item.action_type} · {item.field_id} · {item.decision_id}
          </option>)}
        </select>
      </label>
      {selected && <>
        <p>{selected.reason_ar} · الخطر {selected.risk_level}. سيخرج الإشعار من الطابور ويصبح من مسؤوليتك. لا تُنفّذ أي مهمة تلقائيًا.</p>
        <button type="button" disabled={busy} className={button} onClick={() => void send(async signal => {
          const result = await claimHandoff(operator, selected, signal);
          refresh();
          return result;
        })}>تأكيد استلام هذا الإشعار</button>
      </>}
    </>}
  </div>;
}
