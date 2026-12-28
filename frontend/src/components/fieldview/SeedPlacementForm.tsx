import { useEffect, useRef, useState } from 'react';
import { soilApi } from '../../services/api/client';
import { getAuthScope, getTenantId } from '../../lib/authStorage';

/** A depth already recorded for this season, which a new entry may correct. */
export interface RecordedDepth { observation_id: string; value: number; source_id: string }

const REFUSALS: Record<string, string> = {
  placement_sample_already_recorded: 'رقم العينة مسجّل بقياس آخر. استعمل رقمًا جديدًا، أو اختر القياس الذي تصحّحه.',
  placement_correction_of_another_season: 'القياس المراد تصحيحه ليس من هذا الموسم.',
  soil_observation_supersession_target_invalid_or_already_replaced: 'صُحّح هذا القياس من قبل. أعد قراءة الأدلة الحقلية.',
  placement_sowing_date_required: 'سجّل تاريخ البذر لهذا الموسم قبل حفظ قياس العمق، ثم أعد المحاولة.',
  placement_time_before_sowing: 'وقت القياس قبل تاريخ بذر هذا الموسم المسجّل. راجع وقت القياس، أو تاريخ البذر في بيانات الموسم.',
  placement_time_too_old: 'وقت القياس أقدم من أي موسم مزروع. راجع التاريخ.',
};
function refusal(error: unknown): string {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  if (!response) return 'لم يصل رد الخادم. أعد الإرسال بالقيم نفسها؛ لن يتكرر القياس.';
  if (response.status === 403) return 'لا تملك صلاحية تسجيل قياس لهذا الحقل.';
  const detail = response.data?.detail;
  if (typeof detail === 'string' && Object.prototype.hasOwnProperty.call(REFUSALS, detail)) return REFUSALS[detail];
  if (response.status === 409) return 'لم يعد هذا الموسم نشطًا للحقل. أعد فتح الحقل.';
  return 'لم يُسجَّل القياس. راجع القيم ثم أعد المحاولة.';
}

/** Records a depth a person measured. It decides nothing and sets no machine. */
export default function SeedPlacementForm({ fieldId, seasonId, scope, recorded, onRecorded }: {
  fieldId: string; seasonId: string; scope: string; recorded: RecordedDepth[]; onRecorded: () => void;
}) {
  const [depth, setDepth] = useState('');
  const [dug, setDug] = useState('');
  const [sample, setSample] = useState('');
  const [when, setWhen] = useState('');
  const [replaces, setReplaces] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  const depthMm = depth.trim() ? Number(depth) : NaN;
  // To a tenth of a millimetre, which is what the service keeps of the band.
  const dugMm = dug.trim() ? Math.round(Number(dug) * 10) / 10 : NaN;
  const time = when ? new Date(when) : null;
  const ahead = time !== null && time.getTime() > Date.now() + 120_000;
  const corrected = recorded.some((r) => r.observation_id === replaces) ? replaces : '';
  const ready = depthMm >= 0 && dugMm > 0 && depthMm <= dugMm && dugMm <= 300 && sample.trim() !== ''
    && time !== null && Number.isFinite(time.getTime()) && !ahead && (!corrected || reason.trim() !== '');

  async function send() {
    if (!ready || busy || !time || getAuthScope() !== scope) return;
    setBusy(true); setMessage(null);
    try {
      const { data } = await soilApi.post('/v1/soil/observations', {
        tenant_id: getTenantId(), field_id: fieldId, property: 'sowing_depth', value: depthMm, unit: 'mm',
        depth_from_cm: 0, depth_to_cm: Math.round(dugMm * 10) / 100,
        observed_at: time.toISOString(), source_type: 'field', source_id: sample.trim(),
        procedure_id: 'manual-seed-placement.v1', idempotency_key: `seed-placement:${seasonId}:${sample.trim()}`,
        provenance: { season_id: seasonId, surface_reference: 'finished_mineral_soil_surface' },
        ...(corrected ? { supersedes_observation_id: corrected, supersession_reason: reason.trim() } : {}),
      }, { expectedAuthScope: scope });
      if (!alive.current || getAuthScope() !== scope) return;
      if (!data?.observation_id || !['created', 'duplicate'].includes(data.status) || data.operational_eligible !== false) {
        throw new Error('unexpected answer');
      }
      setMessage({ ok: true, text: data.status === 'duplicate' ? 'القياس مسجّل من قبل؛ لم يتكرر.' : 'سُجّل القياس باسمك، بلاغًا لم يُتحقق منه.' });
      setDepth(''); setSample(''); setReplaces(''); setReason('');
      onRecorded();
    } catch (error) {
      if (alive.current && getAuthScope() === scope) setMessage({ ok: false, text: refusal(error) });
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  const input = 'rounded border p-1 text-slate-900';
  return (
    <fieldset className="rounded border p-2 space-y-2 text-xs" disabled={busy}>
      <legend>تسجيل عمق بذرة قِيس في الحقل</legend>
      <p>قِس من سطح التربة المعدنية بعد التسوية إلى البذرة. القياس دليل مسجّل، لا توصية ولا ضبط آلة.</p>
      <div className="flex flex-wrap gap-2">
        <label>عمق البذرة (مم) <input type="number" min="0" max="300" step="any" value={depth} onChange={(e) => setDepth(e.target.value)} className={`w-20 ${input}`} /></label>
        <label>العمق الذي حُفر وفُحص (مم) <input type="number" min="0" max="300" step="any" value={dug} onChange={(e) => setDug(e.target.value)} className={`w-20 ${input}`} /></label>
        <label>رقم العينة أو موضعها <input type="text" maxLength={160} value={sample} onChange={(e) => setSample(e.target.value)} className={`w-36 ${input}`} /></label>
        <label>وقت القياس <input type="datetime-local" value={when} onChange={(e) => setWhen(e.target.value)} className={input} /></label>
      </div>
      {ahead && <p role="status">وقت القياس في المستقبل.</p>}
      {depthMm > dugMm && <p role="status">عمق البذرة أكبر من العمق الذي حُفر.</p>}
      {dugMm > 100 && <p role="status">يُحفظ القياس، ولا يُعرض دليلًا لمهد البذرة لأن الحفر أعمق من 100 مم.</p>}
      {recorded.length > 0 && <label className="block">يصحّح قياسًا سابقًا <select value={corrected} onChange={(e) => setReplaces(e.target.value)} className={input}>
        <option value="">لا</option>
        {recorded.map((r) => <option key={r.observation_id} value={r.observation_id}>{r.source_id}: {r.value} مم</option>)}
      </select></label>}
      {corrected && <label className="block">سبب التصحيح (وأعطِ العينة رقمًا جديدًا) <input type="text" maxLength={160} value={reason} onChange={(e) => setReason(e.target.value)} className={`w-full ${input}`} /></label>}
      <button type="button" className="rounded border p-1 disabled:opacity-50" disabled={!ready || busy} onClick={() => void send()}>
        {busy ? 'جارٍ التسجيل…' : 'تسجيل القياس'}
      </button>
      {message && <p role={message.ok ? 'status' : 'alert'}>{message.text}</p>}
    </fieldset>
  );
}
