import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { isAxiosError } from 'axios';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { commandId } from '../lib/commandId';
import { getAuthScope } from '../lib/authStorage';
import type { ProposalScope } from '../services/api/governedLearning';
import {
  decidePromotion, ownReleases, pendingReleases, queueLimit, registerEvaluation, ReleaseError, requestActivation,
  reviewActivation, reviewable, type Command, type Environment, type Pending, type Promotion,
  type Review, type Run, type SavedRelease,
} from '../services/api/modelRelease';

const input = 'mt-1 block w-full rounded border border-slate-500 bg-sahool-surface p-2';
const button = 'rounded border border-slate-500 px-3 py-1 disabled:opacity-50';
const grid = 'grid gap-2 md:grid-cols-2';
const field = (data: FormData, key: string) => String(data.get(key) ?? '').trim();
const number = (data: FormData, key: string) => Number(field(data, key) || NaN);
const targetName = (target: Environment) => target === 'staging' ? 'التأهيل' : 'الإنتاج';

function Field({name, title, kind = 'text', minimum, integer = false}: {
  name: string; title: string; kind?: 'text' | 'digest' | 'number' | 'datetime-local' | 'optional';
  minimum?: number; integer?: boolean;
}) {
  return <label>{title}
    <input name={name} dir="ltr" className={input} required={kind !== 'optional'}
      type={kind === 'number' || kind === 'datetime-local' ? kind : 'text'}
      min={minimum} step={kind === 'number' && !integer ? 'any' : undefined}
      pattern={kind === 'digest' ? '[A-Fa-f0-9]{64}' : undefined} maxLength={kind === 'digest' ? 64 : 512} />
  </label>;
}

function failure(error: unknown) {
  if (error instanceof ReleaseError) return error.message;
  if (isAxiosError(error)) {
    switch (error.response?.status) {
      case 401: case 403: return 'الصلاحية غير متاحة أو يتطلب الإجراء مراجعًا مستقلًا.';
      case 404: case 409: return 'السجل تغيّر أو سبق حسمه. تحقق من النسخة والبيئة وبصمة البيانات قبل المتابعة.';
      case 422: return 'لم يقبل الخادم المدخلات. راجع القياسات والأدلة والتواريخ.';
    }
  }
  return 'تعذّر تأكيد التسجيل. أعد الطلب نفسه للتحقق من إيصال الخادم.';
}

// One submission per confirmed stage. A retry of the same values retains its
// command key. Neither keys nor artifact locations survive a session switch.
function ReleaseForm({scope, action, confirm, children, submit}: {
  scope: ProposalScope; action: string; confirm: string; children: ReactNode;
  submit: (ctx: Command, fields: FormData) => Promise<void>;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const prior = useRef<{values: string; key: string} | null>(null);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => {
    const unsubscribe = useAuthStore.subscribe((current, previous) => {
      if (current.token !== previous.token || current.tenantId !== previous.tenantId ||
          current.user?.id !== previous.user?.id || current.user?.role !== previous.user?.role ||
          !current.isAuthenticated || current.isDemoMode) pending.current?.abort();
    });
    return () => { unsubscribe(); pending.current?.abort(); };
  }, []);
  return <form autoComplete="off" onClickCapture={event => {
    if ((event.target as Element).closest('button[type="button"]')) setConfirmed(false);
  }} onChange={e => {
    if (e.target !== e.currentTarget.elements.namedItem('confirm')) {
      setConfirmed(false);
      setError('');
    }
  }} onSubmit={async event => {
    event.preventDefault();
    if (!confirmed || pending.current) return;
    const fields = new FormData(event.currentTarget);
    const values = JSON.stringify(Array.from(fields.entries()));
    if (prior.current?.values !== values) prior.current = {values, key: commandId()};
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError('');
    try {
      await submit({scope, key: prior.current.key, signal: controller.signal}, fields);
    } catch (err) {
      if (!controller.signal.aborted && pending.current === controller) {
        setError(failure(err));
        pending.current = null;
        setBusy(false);
      }
    }
  }}>
    <fieldset disabled={busy} className="space-y-3">
      {children}
      <label className="flex gap-2">
        <input type="checkbox" name="confirm" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
        {confirm}
      </label>
      {error && <p role="alert" className="text-amber-400">{error}</p>}
      <button type="submit" disabled={!confirmed || busy}
        className="rounded bg-emerald-700 px-3 py-2 text-white disabled:opacity-50">
        {busy ? 'جارٍ التسجيل…' : action}
      </button>
    </fieldset>
  </form>;
}

function EvaluationForm({scope, onRun}: {scope: ProposalScope; onRun: (run: Run) => void}) {
  const [rows, setRows] = useState(1);
  return <ReleaseForm scope={scope} action="تسجيل التقييم" confirm="طابقت التقرير مع نسخة البيانات والنموذج"
    submit={async (ctx, data) => {
      const run = await registerEvaluation(ctx, {
        model_id: field(data, 'model'), feature_set_id: field(data, 'features') || null,
        evaluator_version: field(data, 'evaluator'), dataset_count: number(data, 'count'),
        candidate_artifact_uri: field(data, 'uri'), artifact_format: field(data, 'format'),
        dataset_fingerprint: field(data, 'dataset').toLowerCase(),
        candidate_artifact_digest: field(data, 'digest').toLowerCase(),
        metrics: Array.from({length: rows}, (_,i) => ({
          metric: field(data, 'metric'+i), baseline: number(data, 'baseline'+i), candidate: number(data, 'candidate'+i),
        })),
        holdout: {
          tested_independent_fields: number(data, 'fields'), tested_independent_seasons: number(data, 'seasons'),
          dataset_frozen_at: field(data, 'freeze') + 'Z', evaluation_completed_at: field(data, 'completed') + 'Z',
        },
      });
      if (!ctx.signal.aborted) onRun(run);
    }}>
    <p>أدخل نتائج تقرير تقييم مكتمل خارج المنصة. يطابق الخادم عدد العينات والبصمة مع سجل المعايرة قبل الحفظ. التسجيل لا يدرّب النموذج.</p>
    <div className={grid}>
      <Field name="model" title="معرّف النموذج" />
      <Field name="features" title="مجموعة السمات (اختياري)" kind="optional" />
      <Field name="evaluator" title="إصدار أداة التقييم" />
      <Field name="count" title="عدد عينات المعايرة" kind="number" minimum={1} integer />
      <Field name="dataset" title="بصمة مجموعة البيانات SHA-256" kind="digest" />
      <Field name="digest" title="بصمة النموذج المرشّح SHA-256" kind="digest" />
      <Field name="uri" title="رابط النموذج دون بيانات اعتماد" />
      <Field name="format" title="صيغة النموذج" />
    </div>
    <h4 className="font-semibold">اختبار مستقل على حقلين وموسمين على الأقل</h4>
    <div className={grid}>
      <Field name="fields" title="عدد الحقول المستقلة" kind="number" minimum={2} integer />
      <Field name="seasons" title="عدد المواسم المستقلة" kind="number" minimum={2} integer />
      <Field name="freeze" title="تجميد البيانات بالتوقيت العالمي" kind="datetime-local" />
      <Field name="completed" title="اكتمال التقييم بالتوقيت العالمي" kind="datetime-local" />
    </div>
    {Array.from({length: rows}, (_,i) => <div key={i} className="grid gap-2 md:grid-cols-3">
      <Field name={'metric'+i} title={'المقياس '+(i+1)} />
      <Field name={'baseline'+i} title={'القيمة المرجعية '+(i+1)} kind="number" />
      <Field name={'candidate'+i} title={'قيمة المرشّح '+(i+1)} kind="number" />
    </div>)}
    <div className="flex gap-2">
      <button type="button" className={button} onClick={() => setRows(rows+1)}>إضافة مقياس</button>
      <button type="button" className={button} disabled={rows === 1} onClick={() => setRows(rows-1)}>حذف المقياس الأخير</button>
    </div>
  </ReleaseForm>;
}

function Evidence({run}: {run: Run | Pending}) {
  return <div className="rounded border border-slate-700 p-3 space-y-1 break-all">
    <p>النموذج <bdi>{run.model_id}</bdi> · السمات <bdi>{run.feature_set_id || 'غير محددة'}</bdi> · إصدار التقييم <bdi>{run.evaluator_version}</bdi></p>
    <p>سجل التقييم <bdi>{run.evaluation_run_id}</bdi></p>
    <p>بصمة المرشّح <bdi>{run.candidate_artifact_digest}</bdi></p>
    <p>عينات المعايرة {run.dataset_count} · بصمة البيانات <bdi>{run.dataset_fingerprint}</bdi></p>
    <table className="w-full text-center">
      <thead><tr><th>المقياس</th><th>المرجع</th><th>المرشّح</th>{'primary_metric' in run && <th>التحسّن الموقّع</th>}</tr></thead>
      <tbody>{run.metrics.map(m => <tr key={m.metric}>
        <th>{m.metric}</th><td>{m.baseline}</td><td>{m.candidate}</td>
        {'delta' in m && <td dir="ltr">{String(m.delta)}</td>}
      </tr>)}</tbody>
    </table>
  </div>;
}

function PreviousReleases({scope, session, resume}: {
  scope: ProposalScope; session: string; resume: (item: SavedRelease) => void;
}) {
  const query = useQuery({
    queryKey: ['my-model-releases', session], queryFn: ({signal}) => ownReleases(scope, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  if (query.isFetching) return <p role="status">جارٍ جلب التقييمات…</p>;
  if (query.isError || query.isPlaceholderData || !query.data) return <p role="alert">تعذّرت قراءة سجل تقييماتك.</p>;
  if (!query.data.length) return <p role="status">لا توجد تقييمات سابقة لهذا الحساب.</p>;
  return <>
    <p>آخر {queueLimit} تقييمًا سجّلتها في هذه الجهة. اختر النسخة لمتابعة الخطوة التالية.</p>
    {query.data.map((item, i) => item
      ? <button key={item.run.evaluation_run_id} className={button} type="button"
          onClick={() => resume(item)}>متابعة {item.run.model_id} · {item.run.evaluation_run_id}</button>
      : <p key={i}>تعذّر استئناف أحد التقييمات لنقص بياناته.</p>)}
  </>;
}

function ReleaseSteps({scope, session}: {scope: ProposalScope; session: string}) {
  const [history, setHistory] = useState(false);
  const [targets, setTargets] = useState<Environment[]>([]);
  const [run, setRun] = useState<Run>();
  const [promotion, setPromotion] = useState<Promotion>();
  const [receipt, setReceipt] = useState<string>();
  if (!run) return <>
    <button type="button" className={button} onClick={() => setHistory(!history)}>
      {history ? 'العودة إلى تقييم جديد' : 'استئناف تقييم سابق'}
    </button>
    {history ? <PreviousReleases scope={scope} session={session} resume={entry => {
      setRun(entry.run); setPromotion(entry.promotion); setTargets(entry.targets);
    }} /> : <EvaluationForm scope={scope} onRun={setRun} />}
  </>;
  return <>
    <Evidence run={run} />
    {!promotion ? <ReleaseForm scope={scope} action="تسجيل قرار الترقية" confirm="راجعت اتجاه المقياس وحدود السياسة"
      submit={async (ctx, data) => {
        const result = await decidePromotion(ctx, run, {
          primary_metric: field(data, 'primary'), policy_version: field(data, 'policy'),
          lower_is_better: field(data, 'direction') === 'lower',
          min_improvement: number(data, 'improvement'), max_regression: number(data, 'regression'),
        });
        if (!ctx.signal.aborted) setPromotion(result);
      }}>
      <p>يُحسم قرار الترقية مرة واحدة لهذا التقييم. تخضع المقاييس الأخرى لحد التراجع ويحدد الخادم اتجاهها من أسمائها.</p>
      <div className={grid}>
        <Field name="policy" title="إصدار سياسة الترقية" />
        <label>المقياس الأساسي<select className={input} name="primary" required>
          {run.metrics.map(m => <option key={m.metric}>{m.metric}</option>)}
        </select></label>
        <label>اتجاه التحسّن<select className={input} name="direction" required defaultValue="">
          <option value="">اختر الاتجاه</option><option value="higher">الأعلى أفضل</option><option value="lower">الأقل أفضل</option>
        </select></label>
        <Field name="improvement" title="أدنى تحسّن" kind="number" minimum={0} />
        <Field name="regression" title="أقصى تراجع للمقاييس الأخرى" kind="number" minimum={0} />
      </div>
    </ReleaseForm> : <>
      <p>سياسة <bdi>{promotion.policy_version}</bdi> · قرار الترقية <bdi>{promotion.promotion_decision_id}</bdi></p>
      {targets.length > 0 && <p>سبق تسجيل طلب للبيئات التالية · {targets.map(targetName).join('، ')}. لا يثبت الطلب تفعيل النموذج.</p>}
      {!promotion.eligible
        ? <p role="status">رُفضت الترقية. {promotion.reason === 'guardrail_regression' ? 'تجاوز أحد المقاييس حد التراجع.' : 'لم يتحقق التحسّن المطلوب.'}</p>
        : targets.includes('staging') && targets.includes('production') ? null
        : receipt ? <p role="status">سُجّل طلب التفعيل للمراجعة المستقلة في كونسول الموافقات. لم يتغير النموذج النشط. <bdi>{receipt}</bdi></p>
        : <ReleaseForm scope={scope} action="إرسال طلب التفعيل" confirm="أؤكد إرسال الطلب لهذه البيئة إلى مراجع مستقل"
          submit={async (ctx, data) => {
            const id = await requestActivation(ctx, promotion, field(data, 'target') as Environment);
            if (!ctx.signal.aborted) setReceipt(id);
          }}>
          <p>مؤهل لطلب التفعيل. يلزم قرار مراجع مستقل قبل إنشاء أي أمر للسجل.</p>
          <label>البيئة المستهدفة<select className={input} name="target" required defaultValue="">
            <option value="">اختر البيئة</option>
            {!targets.includes('staging') && <option value="staging">التأهيل</option>}
            {!targets.includes('production') && <option value="production">الإنتاج</option>}
          </select></label>
        </ReleaseForm>}
    </>}
  </>;
}

function ReviewForm({scope, item, complete}: {
  scope: ProposalScope; item: Pending; complete: (message: string) => void;
}) {
  const [decision, setDecision] = useState('');
  return <ReleaseForm scope={scope} action="تسجيل مراجعة التفعيل" confirm="طابقت البصمة والبيئة والقياسات وأؤكد قراري"
    submit={async (ctx, data) => {
      if (decision !== 'approved' && decision !== 'rejected') throw new ReleaseError('اختر قرار المراجعة.');
      const review_reason = field(data, 'reason');
      const review: Review = decision === 'approved' ? {
        review_decision: 'approved', review_reason, registry_alias: field(data, 'alias'),
        previous_artifact_uri: field(data, 'uri'), previous_artifact_digest: field(data, 'digest').toLowerCase(),
      } : {review_decision: 'rejected', review_reason};
      const id = await reviewActivation(ctx, item, review);
      if (!ctx.signal.aborted) complete((decision === 'approved'
        ? 'سُجّلت الموافقة وأُدرج أمر في الطابور. لم يتأكد تنفيذ الأمر. ' : 'سُجّل الرفض دون إنشاء أمر. ') + id);
    }}>
    <Evidence run={item} />
    <p>المقياس الأساسي <bdi>{item.primary_metric}</bdi> · السياسة <bdi>{item.policy_version}</bdi> · قرار الترقية <bdi>{item.promotion_decision_id}</bdi></p>
    <label>قرار التفعيل<select className={input} required value={decision} name="decision" onChange={e => setDecision(e.target.value)}>
      <option value="">اختر القرار</option><option value="rejected">رفض</option><option value="approved">موافقة وإدراج أمر في الطابور</option>
    </select></label>
    {decision === 'approved' && <>
      <p className="text-amber-400">الموافقة تُنشئ أمرًا قابلًا للتنفيذ في بيئة {targetName(item.target_environment)}. تحقق من مرجع الرجوع في السجل.</p>
      <Field name="alias" title="الاسم المستعار في السجل" />
      <Field name="uri" title="رابط النسخة السابقة دون بيانات اعتماد" />
      <Field name="digest" title="بصمة النسخة السابقة SHA-256" kind="digest" />
    </>}
    <label>سبب القرار<textarea className={input} name="reason" required maxLength={2000} /></label>
  </ReleaseForm>;
}

function ActivationQueue({scope, session}: {scope: ProposalScope; session: string}) {
  const [id, setId] = useState<string>();
  const [message, setMessage] = useState('');
  const queue = useQuery({
    queryKey: ['model-activation-queue', session],
    queryFn: ({signal}) => pendingReleases(scope, signal), retry: false, gcTime: 0,
    refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const chosen = queue.data?.find(item => item?.activation_request_id === id && reviewable(item));
  return <>
    <p>أقدم {queueLimit} طلبًا معلّقًا. تتطلب مراجعة كل طلب مالكًا آخر غير مقدّم الطلب.</p>
    {!chosen && <button type="button" className={button} disabled={queue.isFetching}
      onClick={() => { setMessage(''); void queue.refetch(); }}>تحديث طلبات التفعيل</button>}
    {message ? <p role="status">{message}</p>
      : queue.isFetching ? <p role="status">جارٍ جلب الطلبات…</p>
      : queue.isError || !queue.data || queue.isPlaceholderData ? <p role="alert">تعذّرت قراءة طلبات التفعيل من الخادم.</p>
      : !queue.data.length ? <p role="status">لا توجد طلبات تفعيل معلّقة.</p>
      : chosen ? <>
        <p>مراجعة <bdi>{chosen.model_id}</bdi> · {targetName(chosen.target_environment)} · <bdi>{chosen.activation_request_id}</bdi></p>
        <ReviewForm key={id} scope={scope} item={chosen} complete={receipt => {setId(undefined); setMessage(receipt);}} />
      </> : queue.data.map((item, i) => reviewable(item)
        ? <button className={button} type="button" key={item.activation_request_id} onClick={() => setId(item.activation_request_id)}>
          مراجعة {item.model_id} · {targetName(item.target_environment)} · {item.activation_request_id}
        </button>
        : <p key={i}>{item?.independent === false ? 'طلبك بانتظار مراجعة مالك آخر.' : 'أحد الطلبات يفتقد دليلًا صالحًا للمراجعة.'}</p>)}
  </>;
}

function Disclosure({scope, session, review}: {scope: ProposalScope; session: string; review: boolean}) {
  const [open, setOpen] = useState(false);
  const title = review ? 'مراجعة طلبات تفعيل النماذج' : 'تقييم نموذج وطلب تفعيله';
  return <section aria-label={title} className="rounded-xl border border-slate-700 p-4 text-sm text-sahool-text">
    <button type="button" className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)}>{title}</button>
    {open && <div className="mt-3 space-y-3">
      {review ? <ActivationQueue scope={scope} session={session} /> : <ReleaseSteps scope={scope} session={session} />}
    </div>}
  </section>;
}

function ScopedPanel({review}: {review: boolean}) {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(s => s.user);
  if (!identity?.[0] || user?.tenant_id !== identity[0] || user.id == null ||
      !(identity[2] === 'owner' || (!review && identity[2] === 'manager'))) return null;
  const tenant = identity[0], actor = String(identity[1]), session = JSON.stringify(identity);
  const authScope = JSON.stringify([tenant, actor]);
  if (getAuthScope() !== authScope) return null;
  return <Disclosure key={session} scope={{tenant, actor, authScope}} session={session} review={review} />;
}

export function ActivationReviewPanel() { return <ScopedPanel review />; }
export default function ModelReleasePanel() { return <ScopedPanel review={false} />; }
