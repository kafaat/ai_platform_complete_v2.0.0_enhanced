import { useEffect, useRef, useState } from 'react';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { provisionDevice, type Lease } from '../services/api/deviceLeases';

type Target = { fieldId: string; deviceId: string };
export default function DeviceLeaseControl(props: Target) {
  const identity = useAuthSessionQueryIdentity();
  if (!identity) return null;
  return <Controls {...props} key={JSON.stringify([identity, props.fieldId, props.deviceId])} />;
}

function Controls({ fieldId, deviceId }: Target) {
  const integrations = useFieldIntegrations(fieldId, null, deviceId);
  const enabled = integrations.data?.links.leases === true;
  const [available, setAvailable] = useState(false);
  const [pending, setPending] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const [voice, setVoice] = useState(false);
  const [lease, setLease] = useState<Lease>();
  const [note, setNote] = useState('');
  const busy = useRef<AbortController | null>(null);
  useEffect(() => () => busy.current?.abort(), []);
  useEffect(() => {
    const request = new AbortController();
    setAvailable(false);
    if (enabled) {
      void provisionDevice({ field_id: fieldId, device_id: deviceId, action: 'availability' }, request.signal)
        .then(ok => { if (!request.signal.aborted) setAvailable(ok === true); })
        .catch(() => { if (!request.signal.aborted) setAvailable(false); });
    }
    return () => request.abort();
  }, [enabled, deviceId, fieldId]);
  useEffect(() => {
    if (!lease) return;
    const timer = window.setTimeout(() => {
      setLease(undefined);
      setNote('انتهت مدة الجلسة.');
    }, Math.max(0, lease.expires_at * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [lease]);

  async function submit() {
    if (busy.current || (!lease && (!accepted || !voice || !available || !enabled))) return;
    const request = new AbortController();
    busy.current = request;
    setPending(true);
    setNote('');
    const binding = { field_id: fieldId, device_id: deviceId };
    try {
      const result = await provisionDevice(lease
        ? { ...binding, action: 'revoke', session_id: lease.session_id }
        : { ...binding, action: 'grant', consent: true, voice_consent: true }, request.signal);
      if (request.signal.aborted) return;
      if (typeof result === 'object') setLease(result);
      else {
        setLease(undefined);
        setNote(result === 'closed' ? 'أُلغيت جلسة الجهاز.' : 'الجلسة غير متاحة لهذا الحساب.');
      }
    } catch {
      if (!request.signal.aborted) setNote('تعذّر تأكيد حالة الجلسة. لا تفترض نجاح الإجراء.');
    } finally {
      if (busy.current === request) {
        busy.current = null;
        if (!request.signal.aborted) {
          setVoice(false);
          setAccepted(false);
          setPending(false);
        }
      }
    }
  }

  if ((!enabled || !available) && !lease && !note) return null;
  return <section className="mb-4 space-y-2 rounded-xl border border-slate-600 p-3 text-sm" dir="rtl">
    <h3>جلسة الجهاز الصوتية للقراءة فقط</h3>
    {lease ? <p>تنتهي في {new Date(lease.expires_at * 1000).toLocaleTimeString('ar')}</p>
      : available && enabled && <>
        <label className="block"><input type="checkbox" checked={accepted} onChange={e => setAccepted(e.target.checked)} /> أوافق على ربط هذا الجهاز بالحقل</label>
        <label className="block"><input type="checkbox" checked={voice} onChange={e => setVoice(e.target.checked)} /> أوافق على معالجة الصوت محلياً لهذه الجلسة</label>
      </>}
    {(lease || (available && enabled)) && <button className="rounded bg-emerald-800 px-3 py-2 text-white disabled:opacity-50"
      type="button" disabled={pending || (!lease && !(voice && accepted))} onClick={() => void submit()}>
      {lease ? 'إلغاء الجلسة' : 'تزويد الجهاز بجلسة مؤقتة'}
    </button>}
    {note && <p role="status">{note}</p>}
  </section>;
}
