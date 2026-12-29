import { useState } from 'react';
import {
  calibrationErrorAr, changeFieldRaw, fetchDecisionLineage, loadFieldRaw,
  previewStressReview, submitStressEvidenceReview,
  type AdaptApplyInput, type AdaptApplyResult, type LineageOutcome, type RawState,
  type ReviewedProposal,
} from '../services/api/calibration';

const input = 'rounded border border-amber-700 bg-transparent px-2 py-2 text-sahool-text w-full';
const button = 'rounded bg-amber-700 px-3 py-2 text-white disabled:opacity-40';
const box = 'rounded-xl border border-amber-700/50 p-4 space-y-3 text-sm text-sahool-text';
const future = (s: string) => Date.parse(s) > Date.now();
const refusal = (e: unknown) => calibrationErrorAr(e) ?? 'تعذّر التحقق من النتيجة. راجع السجل قبل إعادة المحاولة.';

function eligible(row: LineageOutcome) {
  const provenance = row.metrics?.outcome_provenance as { planned_sources?: Record<string, string> } | undefined;
  return row.outcome_id && row.field_id && row.decision_id &&
    provenance?.planned_sources?.predicted_stress_days === 'decision_record' &&
    [row.planned?.predicted_stress_days, row.actual?.observed_stress_days].every(
      n => typeof n === 'number' && Number.isInteger(n) && n >= 0);
}

export function rawExplanation(effect: RawState['effect']) {
  const messages: Record<string, string> = {
    inactive: 'لا يوجد تفعيل سارٍ لهذه المرحلة.',
    revoked: 'أُلغي التفعيل. لم تتغيّر أرصدة الأيام السابقة.',
    rainfed_field: 'الحقل مطري، فلا تؤثر المعايرة في الري.',
    next_ledger_run: 'تسود عتبة الدفتر الحالية. يبدأ الأثر عند حساب الرصيد اليومي التالي.',
    no_water_ledger: 'لا يوجد دفتر ماء. لا يمكن إثبات الأثر قبل حساب الرصيد.',
    ledger_depletion_unavailable: 'عجز الماء غير متاح في الدفتر، والأثر غير محسوم.',
    field_location_missing: 'الموقع ناقص، فلا يستطيع العامل حساب العتبة.',
    field_elevation_missing: 'الارتفاع ناقص، فلا يستطيع العامل حساب العتبة.',
    field_crop_differs: 'محصول الحقل يختلف عن محصول الموسم، فلا تنفذ المعايرة.',
  };
  if (effect.reason) return messages[effect.reason] ?? 'سبب الأثر غير معروف.';
  return effect.takes_effect === true ? 'تدخل المعايرة في حساب التوصية الآن.' : 'لم يُثبت أثر المعايرة.';
}

type Props = {
  canApply: boolean;
  region: string;
  source: string;
  apply: (input: AdaptApplyInput) => Promise<AdaptApplyResult>;
  refresh: () => void;
};

export default function CalibrationEvidencePanel({ region, source, apply, refresh, canApply }: Props) {
  const [decision, setDecision] = useState('');
  const [rows, setRows] = useState<LineageOutcome[]>([]);
  const [refs, setRefs] = useState<Map<string, string>>(new Map());
  const [expiry, setExpiry] = useState('');
  const [independent, setIndependent] = useState(false);
  const [review, setReview] = useState('');
  const [preview, setPreview] = useState<ReviewedProposal>();
  const [confirm, setConfirm] = useState(false);
  const [applied, setApplied] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');

  function selectReview(id: string) {
    setReview(id);
    setConfirm(false);
    setPreview(undefined);
  }
  function editRefs(next: Map<string, string>) {
    setRefs(next);
    setIndependent(false);
    selectReview('');
    setMessage('');
  }
  async function run(task: () => Promise<void>) {
    if (busy) return;
    setMessage('');
    setBusy(true);
    try { await task(); }
    catch (e) { setPreview(undefined); setConfirm(false); setMessage(refusal(e)); }
    finally { setBusy(false); }
  }
  async function loadDecision() {
    const id = decision.trim();
    const result = await fetchDecisionLineage(id);
    const valid = result.outcomes.filter(row => row.decision_id === id && eligible(row));
    if (result.decision_id !== id || !valid.length) {
      setMessage('لا توجد نتائج موثّقة تجمع التوقّع من القرار والرصد الحقلي.'); return;
    }
    setRows(previous => [...previous.filter(row => row.decision_id !== id), ...valid]);
    editRefs(new Map([...refs].filter(([key]) => !rows.some(row => row.decision_id === id && row.outcome_id === key))));
    setDecision('');
  }
  const entries = [...refs].map(([key, value]) => [key, value.trim()] as const);
  const selected = rows.filter(row => refs.has(row.outcome_id));
  const valid = independent && future(expiry) && entries.length > 0 && entries.length <= 250 &&
    entries.every(([, ref]) => ref) && new Set(entries.map(([, ref]) => ref)).size === entries.length &&
    new Set(selected.map(row => row.decision_id)).size === entries.length;

  async function issue() {
    if (!valid) return;
    selectReview('');
    const result = await submitStressEvidenceReview(region, {
      observation_refs: Object.fromEntries(entries), independent_observations_confirmed: true,
      valid_until: new Date(expiry).toISOString(),
    });
    if (!result.review_id || !result.cohort_digest) throw new Error();
    selectReview(result.review_id);
    setIndependent(false);
    setMessage('صدرت المراجعة. فرق الإجهاد بالأيام ' + result.mean_stress_delta);
    refresh();
  }

  async function commit() {
    if (!canApply || !preview || !confirm || preview.status !== 'auto_apply_eligible') return;
    const gate = preview.review_gate;
    selectReview('');
    if (!future(gate.valid_until)) { setMessage('انتهت صلاحية المراجعة.'); return; }
    const result = await apply({
      review_id: gate.review_id, decision_id: preview.decision_id, confirm: true,
      ...(source.trim() ? { source_ar: source.trim() } : {}),
    });
    if (!result.applied) { setMessage('لم يُطبّق التغيير. أعد المعاينة.'); return; }
    setApplied(gate.review_id);
    setMessage('حُفظ التعديل الإقليمي. يتطلب تفعيله للحقل تأكيداً مستقلاً.');
  }

  return <>
    <fieldset className={box} disabled={busy}>
      <legend className="font-bold">مراجعة نتائج الإجهاد</legend>
      <label className="block">معرّف القرار
        <input className={input} dir="ltr" value={decision} onChange={e => setDecision(e.target.value)} />
      </label>
      <button className={button} disabled={!decision.trim()} onClick={() => run(loadDecision)}>جلب نتائج القرار</button>
      <p>اختر نتيجة واحدة لكل قرار، وأرفق مرجعاً مستقلاً لكل ملاحظة. يمكنك جلب عدة قرارات.</p>
      {rows.map(row => <div key={row.outcome_id} className="space-y-2 border-t py-2">
        <label><input type="checkbox" checked={refs.has(row.outcome_id)} onChange={e => {
          const next = new Map(refs);
          if (e.target.checked) next.set(row.outcome_id, ''); else next.delete(row.outcome_id);
          editRefs(next);
        }} /> {row.outcome_id} · {row.field_id} · المتوقع {String(row.planned.predicted_stress_days)} والمرصود {String(row.actual.observed_stress_days)} يوم</label>
        {refs.has(row.outcome_id) && <label className="block">مرجع الملاحظة {row.outcome_id}
          <input className={input} maxLength={256} value={refs.get(row.outcome_id)}
            onChange={e => editRefs(new Map(refs).set(row.outcome_id, e.target.value))} />
        </label>}
      </div>)}
      <label className="block">انتهاء المراجعة بالتوقيت المحلي
        <input className={input} type="datetime-local" value={expiry}
          onChange={e => { setExpiry(e.target.value); setIndependent(false); selectReview(''); }} />
      </label>
      <label className="block"><input type="checkbox" checked={independent}
        onChange={e => setIndependent(e.target.checked)} /> أؤكّد استقلال الملاحظات ومراجعها</label>
      <button className={button} disabled={!valid} onClick={() => run(issue)}>إصدار المراجعة</button>
      <label className="block">معرّف مراجعة الدليل
        <input className={input} dir="ltr" value={review} onChange={e => { selectReview(e.target.value); setMessage(''); }} />
      </label>
      <button className={button} disabled={!review.trim() || applied === review.trim()} onClick={() => run(async () => {
        setConfirm(false); setPreview(await previewStressReview(region, review.trim()));
      })}>معاينة التكيّف</button>
      {preview && <div className="space-y-2">
        <p>تنتهي المراجعة في {new Date(preview.review_gate.valid_until).toLocaleString('ar')}</p>
        {preview.proposals.map(p => <p key={p.parameter}>{p.parameter} من {p.current} إلى {p.proposed}</p>)}
        {preview.status !== 'auto_apply_eligible' ? <p>{preview.warnings_ar?.join(' ') || 'لا يوجد تغيير مؤهل للتطبيق.'}</p> : !canApply ?
          <p>سلّم معرّف المراجعة للمالك أو المدير لتأكيد التطبيق.</p> : <>
          <label className="block"><input type="checkbox" checked={confirm} onChange={e => setConfirm(e.target.checked)} /> أؤكّد تطبيق التكيّف المعروض</label>
          <button className={button} disabled={!confirm} onClick={() => run(commit)}>طبّق التكيّف</button>
        </>}
      </div>}
      <p role="status">{busy ? 'جارٍ التحقق…' : message}</p>
    </fieldset>
    <FieldRawPanel key={applied} region={region} initialReview={applied} refresh={refresh} />
  </>;
}

function FieldRawPanel({ region, initialReview, refresh }: Pick<Props, 'region' | 'refresh'> & { initialReview: string }) {
  const [field, setField] = useState('');
  const [state, setState] = useState<RawState>();
  const [review, setReview] = useState(initialReview);
  const [until, setUntil] = useState('');
  const [reference, setReference] = useState('');
  const [digest, setDigest] = useState('');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);

  async function update(action?: 'activate' | 'revoke') {
    if (busy || !field.trim()) return;
    if (action && (!state || !window.confirm(
      (action === 'activate' ? 'تفعيل' : 'إلغاء') + ' معايرة RAW للحقل ' +
      state.scope.field_id + ' في الموسم ' + state.scope.season_id + ' والمرحلة ' + state.scope.stage + '؟'
    ))) return;
    setBusy(true);
    setMessage('');
    setState(undefined);
    let saved = '';
    try {
      if (action && state) {
        const result = await changeFieldRaw(state, action === 'activate'
          ? { action, review_id: review.trim(), valid_until: new Date(until).toISOString() }
          : { action, evidence_ref: reference.trim(), evidence_sha256: digest.trim() });
        saved = 'حُفظ السجل ' + result.version + '. ' + rawExplanation(result.effect);
        setMessage(saved);
        setReference(''); setDigest(''); setUntil('');
        refresh();
      }
      setState(await loadFieldRaw(region, field.trim()));
    } catch (e) {
      setMessage(saved ? saved + ' تعذّرت إعادة قراءة الحالة الحالية.' : refusal(e));
    } finally { setBusy(false); }
  }

  return <fieldset className={box} disabled={busy}>
    <legend className="font-bold">معايرة عتبة الري RAW للحقل</legend>
    <label className="block">معرّف الحقل
      <input className={input} value={field} onChange={e => {
        setField(e.target.value); setState(undefined); setMessage(''); setReference(''); setDigest(''); setUntil('');
      }} />
    </label>
    <button className={button} disabled={!field.trim()} onClick={() => update()}>قراءة حالة الحقل</button>
    <p role="status">{busy ? 'جارٍ التحقق…' : message}</p>
    {state && <>
      <p>الموسم {state.scope.season_id} · المحصول {state.scope.crop} · المرحلة {state.scope.stage}</p>
      {state.version && <p>التفعيل {state.version} · الكسر {state.raw_fraction} · حتى {state.valid_until}</p>}
      <p>{rawExplanation(state.effect)}</p>
      {!state.version ? <>
        <label className="block">مراجعة طُبّقت على المنطقة
          <input className={input} dir="ltr" value={review} onChange={e => setReview(e.target.value)} />
        </label>
        <label className="block">انتهاء التفعيل بالتوقيت المحلي
          <input type="datetime-local" className={input} value={until} onChange={e => setUntil(e.target.value)} />
        </label>
        <button className={button} disabled={!review.trim() || !future(until)} onClick={() => update('activate')}>تفعيل RAW</button>
      </> : <>
        <label className="block">مرجع مستند الإلغاء
          <input className={input} maxLength={512} value={reference} onChange={e => setReference(e.target.value)} />
        </label>
        <label className="block">بصمة مستند الإلغاء SHA-256
          <input className={input} dir="ltr" value={digest} onChange={e => setDigest(e.target.value)} />
        </label>
        <button className={button} disabled={!reference.trim() || !/^[0-9a-f]{64}$/.test(digest.trim())}
          onClick={() => update('revoke')}>إلغاء تفعيل RAW</button>
      </>}
    </>}
  </fieldset>;
}
