import { useEffect, useRef, useState } from 'react';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { provisionDevice, type Lease } from '../services/api/deviceLeases';

type Target = { fieldId: string; deviceId: string };
export default function DeviceLeaseControl(props: Target) {
  const identity = useAuthSessionQueryIdentity();
  if (!identity) return null;
  const scope = JSON.stringify([identity[0], String(identity[1])]);
  return <Controls {...props} scope={scope} key={JSON.stringify([identity, props.fieldId, props.deviceId])} />;
}

// Never persist the device session. If a close is not acknowledged, availability
// recovers the same owner's handle on the next visit, without issuing a new grant.
function release(field: string, device: string, scope: string, lease: Lease) {
  if (lease.expires_at * 1000 <= Date.now()) return;
  void provisionDevice({
    field_id: field, device_id: device, action: 'revoke', session_id: lease.session_id,
  }, scope).catch(() => undefined);
}

function Controls({ fieldId, deviceId, scope }: Target & { scope: string }) {
  const integrations = useFieldIntegrations(fieldId, null, deviceId);
  const enabled = integrations.data?.links.leases === true;
  const [available, setAvailable] = useState(false);
  const [pending, setPending] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const [voice, setVoice] = useState(false);
  const [lease, setLease] = useState<Lease>();
  const [note, setNote] = useState('');
  const busy = useRef<AbortController | null>(null);
  const mounted = useRef(true);
  const current = useRef<Lease | undefined>(undefined);
  function remember(value?: Lease) {
    current.current = value;
    setLease(value);
  }
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      // Let an in-flight grant finish so its eventual handle can be revoked.
      if (current.current && !busy.current) release(fieldId, deviceId, scope, current.current);
    };
  }, [deviceId, fieldId, scope]);
  useEffect(() => {
    const request = new AbortController();
    setAvailable(false);
    if (enabled) {
      void provisionDevice({ field_id: fieldId, device_id: deviceId, action: 'availability' }, scope, request.signal)
        .then(result => {
          if (request.signal.aborted || busy.current) return;
          if (typeof result === 'object') remember(result);
          setAvailable(result === true || typeof result === 'object');
        })
        .catch(() => { if (!request.signal.aborted) setAvailable(false); });
    }
    return () => request.abort();
  }, [enabled, deviceId, fieldId, scope]);
  useEffect(() => {
    if (!lease) return;
    const timer = window.setTimeout(() => {
      remember();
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
        : { ...binding, action: 'grant', consent: true, voice_consent: true }, scope, request.signal);
      if (!mounted.current) {
        if (typeof result === 'object') release(fieldId, deviceId, scope, result);
        return;
      }
      if (typeof result === 'object') remember(result);
      else {
        remember();
        setNote(result === 'closed' ? 'أُلغيت جلسة الجهاز.' : 'الجلسة غير متاحة لهذا الحساب.');
      }
    } catch {
      if (mounted.current) setNote('تعذّر تأكيد حالة الجلسة. أعد فتح الجهاز للتحقق قبل المحاولة مجدداً.');
    } finally {
      if (busy.current === request) {
        busy.current = null;
        if (mounted.current && !request.signal.aborted) {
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
    <p>عند تبديل الجهاز أو مغادرة الشاشة نطلب إلغاء الجلسة. أعد فتح الجهاز للتحقق إذا انقطع الاتصال.</p>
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
