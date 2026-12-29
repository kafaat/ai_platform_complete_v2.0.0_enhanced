import { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { readModelEvidence, registerEvaluation, decidePromotion, submitActivation, reviewActivation,
  matchingRelease, type ModelRecord, type Release } from '../services/api/modelGovernance';

const button = 'rounded-lg border px-3 py-2 text-sm disabled:opacity-50';
const input = 'block w-full rounded border bg-transparent px-3 py-2';

export default function ModelGovernancePanel() {
  const ctx = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  if (!ctx || !['manager', 'owner'].includes(String(ctx.session[2]))) return null;
  return <Panel key={JSON.stringify(ctx.session)} ctx={ctx} />;
}

export function registryStatus(row: ModelRecord) {
  if (row.review_decision === 'rejected') return 'رُفض طلب التفعيل';
  if (!row.activation_request_id) return row.decision_state === 'promotion_rejected'
    ? 'لم تتحقق معايير الترقية' : row.decision_state === 'promotion_eligible' ? 'مؤهل لطلب التفعيل' : 'سُجّل التقييم';
  if (!row.activation_review_id || row.review_decision !== 'approved') return 'بانتظار مراجعة مستقلة';
  if (!row.activation_command_id || !row.activation_receipt_id) return 'بانتظار إيصال العامل';
  if (row.activation_state === 'failed') return 'فشل التفعيل';
  if (row.activation_state !== 'activated') return 'حالة السجل غير مؤكدة';
  if (row.rollback_command_id) {
    if (!row.rollback_receipt_id) return 'بانتظار إيصال التراجع';
    if (row.rollback_state === 'rolled_back') return 'أُعيد الإصدار السابق';
    return row.rollback_state === 'failed' ? 'فشل التراجع' : 'حالة التراجع غير مؤكدة';
  }
  return 'تفعيل موثّق بإيصال';
}

function Metrics({ data }: { data: Pick<ModelRecord, 'baseline_metrics' | 'candidate_metrics'> }) {
  return <table className="w-full text-start text-xs">
    <thead><tr><th>المقياس</th><th>الأساس</th><th>المرشّح</th></tr></thead>
    <tbody>{Object.entries(data.candidate_metrics).map(([name, value]) => <tr key={name}>
      <th>{name}</th><td>{data.baseline_metrics[name] ?? '—'}</td><td>{value}</td>
    </tr>)}</tbody>
  </table>;
}

function Panel({ ctx }: { ctx: InspectionScope }) {
  const [model, setModel] = useState('');
  const [features, setFeatures] = useState('');
  const [opened, open] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, notify] = useState('');
  const lock = useRef<symbol | null>(null);
  const lookup = useQuery({
    queryKey: ['model-governance', ctx.session, model.trim(), features.trim()],
    queryFn: () => readModelEvidence(ctx, model.trim(), features.trim() || null),
    enabled: opened, retry: false, staleTime: 0, gcTime: 0,
  });
  const data = opened && !lookup.isFetching && !lookup.isError ? lookup.data : undefined;
  const release = data && matchingRelease(data);
  function clear() { open(false); setReason(''); notify(''); }
  async function save(action: () => Promise<void>) {
    if (lock.current) return;
    const operation = Symbol('save');
    lock.current = operation;
    setBusy(true);
    notify('');
    try {
      await action();
    } catch {
      notify('لم يتأكد الحفظ. راجع السجل المستعاد قبل المحاولة مجدداً.');
    } finally {
      try {
        if (inspectionSessionMatches(ctx)) {
          await lookup.refetch();
          if (inspectionSessionMatches(ctx)) setReason('');
        }
      } finally {
        if (lock.current === operation) {
          lock.current = null;
          setBusy(false);
        }
      }
    }
  }

  function controls(r: Release) {
    if (!data) return null;
    const row = data.model_history?.find(item => item.dataset_fingerprint === data.dataset_fingerprint &&
      item.candidate_artifact_digest === r.evaluation.candidate_artifact_digest);
    if (!row) return <button className={button} onClick={() => save(() => registerEvaluation(ctx, data, r))}>
      تسجيل تقييم المالك</button>;
    if (!row.promotion_decision_id) return <button className={button} onClick={() => save(() => decidePromotion(ctx, row, r))}>
      تطبيق سياسة الترقية</button>;
    if (row.decision_state !== 'promotion_eligible' || row.policy_version !== r.policy.policy_version) return null;
    if (!row.activation_request_id) return <button className={button} onClick={() => save(() => submitActivation(ctx, row, r))}>
      طلب التفعيل في {r.target_environment}</button>;
    if (row.activation_review_id || row.target_environment !== r.target_environment) return null;
    if (ctx.session[2] !== 'owner' || !row.requested_by || row.requested_by === String(ctx.session[1])) {
      return <p>يجب أن يراجع الطلب مالك آخر غير مقدّمه.</p>;
    }
    return <div className="space-y-2">
      <p>الطلب {row.activation_request_id} · {r.registry_alias} · {r.target_environment}</p>
      <p>بصمة الإصدار السابق <bdi>{r.previous_artifact_digest}</bdi></p>
      <label>سبب قرار المراجعة<input className={input} value={reason} onChange={e => setReason(e.target.value)} /></label>
      <button className={button} disabled={!reason.trim()} onClick={() =>
        save(() => reviewActivation(ctx, row, r, 'rejected', reason))}>رفض الطلب</button>
      <button className={button} disabled={!reason.trim()} onClick={() =>
        save(() => reviewActivation(ctx, row, r, 'approved', reason))}>اعتماد الطلب وإحالته للعامل</button>
    </div>;
  }

  return <section aria-label="تقييم النموذج والترقية" dir="rtl" className="space-y-3 rounded-xl border p-4 text-sm break-words">
    <h2 className="font-bold">تقييم النموذج والترقية</h2>
    <fieldset disabled={busy} className="grid gap-2">
      <div className="grid gap-2 sm:grid-cols-2">
        <label>معرّف النموذج<input className={input} value={model} onChange={e => { clear(); setModel(e.target.value); }} /></label>
        <label>مجموعة الخصائص إن وُجدت<input className={input} value={features} onChange={e => { clear(); setFeatures(e.target.value); }} /></label>
      </div>
      <button type="button" className={button} disabled={!model.trim() || lookup.isFetching}
        onClick={() => opened ? void lookup.refetch() : open(true)}>قراءة مجموعة المعايرة وتحديث السجل</button>
      {opened && lookup.isFetching && <p role="status">جارٍ قراءة الأدلة…</p>}
      {opened && lookup.isError && <p role="alert">تعذرت قراءة السجل الموثوق.</p>}
      {notice && <p role="alert">{notice}</p>}
      {data && <>
        <p>عدد النتائج {data.count} · بصمة المجموعة <bdi>{data.dataset_fingerprint ?? 'غير متاحة'}</bdi></p>
        <details><summary>أدلة النتائج</summary>
          {data.items.map(i => <p key={i.learning_attribution_id}>{i.outcome_id} · {i.evidence_snapshot_id}</p>)}
        </details>
        {release ? <>
          <p>مرجع الاعتماد {release.owner_reference} · إصدار المقيّم {release.evaluation.evaluator_version}</p>
          <p>بصمة المرشّح <bdi>{release.evaluation.candidate_artifact_digest}</bdi></p>
          <p>اختبار مستقل في {release.holdout.tested_independent_fields} حقول و{release.holdout.tested_independent_seasons} مواسم</p>
          <Metrics data={release.evaluation} />
          <p>السياسة {release.policy.policy_version} · {release.policy.primary_metric} ·
            {release.policy.lower_is_better ? ' الأقل أفضل' : ' الأعلى أفضل'} · الحد الأدنى للتحسن {release.policy.min_improvement}
            · أقصى تراجع {release.policy.max_regression} · {release.policy.guardrail_metrics.join('، ')}</p>
          {controls(release)}
        </> : <p>لا يتوفر اعتماد مالك مطابق لهذه المجموعة ضمن صلاحياتك. الكتابة متوقفة.</p>}
        {data.model_history?.map(r => <article className="rounded-lg border p-3" key={r.activation_request_id || r.promotion_decision_id || r.evaluation_run_id}>
          <h3 className="font-bold">{registryStatus(r)}</h3>
          <p>تقييم {r.evaluation_run_id} · سياسة {r.policy_version || '—'} · {r.target_environment}</p>
          <p>بصمة المجموعة <bdi>{r.dataset_fingerprint}</bdi></p>
          <p>المرشّح <bdi>{r.candidate_artifact_digest}</bdi></p>
          <Metrics data={r} />
          {r.activation_receipt_id && <p>إيصال التفعيل {r.activation_receipt_id}</p>}
          {r.rollback_receipt_id && <p>إيصال التراجع {r.rollback_receipt_id}</p>}
        </article>)}
      </>}
    </fieldset>
  </section>;
}
