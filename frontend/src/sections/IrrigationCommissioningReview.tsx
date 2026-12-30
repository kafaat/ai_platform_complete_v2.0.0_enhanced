import { useEffect, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import {
  getCurrentCertificate, previewEligibility, type CurrentCertificate, type Scenario,
} from '../services/api/irrigationCommissioning';

const assumptions = {
  decision_approved: 'موافقة القرار مفترضة',
  execution_window_valid: 'نافذة التشغيل صالحة',
  adapter_capable: 'المحوّل يدعم الوضع',
  telemetry_fresh: 'القياسات حديثة',
  blocking_alarm: 'يوجد إنذار مانع',
};
const blocks: Record<string, string> = {
  DECISION_NOT_APPROVED: 'القرار غير معتمد', EXECUTION_WINDOW_INVALID: 'نافذة التشغيل غير صالحة',
  BLOCKING_ALARM: 'يوجد إنذار مانع', ADAPTER_NOT_CAPABLE: 'المحوّل غير مؤهل',
  EXECUTION_MODE_NOT_CERTIFIED: 'الوضع غير مشمول بالشهادة', TELEMETRY_STALE: 'القياسات قديمة',
};
type Target = { field: string; system: string };
type Outcome = Awaited<ReturnType<typeof previewEligibility>>;

export function IrrigationCommissioningReview({ field, system }: Target) {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  if (!context || !field || !system) return null;
  return <Review key={JSON.stringify([context.session, field, system])} context={context} field={field} system={system} />;
}

function Review({ field, system, context }: Target & { context: InspectionScope }) {
  const [certificate, setCertificate] = useState<CurrentCertificate>();
  const [result, setResult] = useState<Outcome>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const canEvaluate = ['owner', 'manager', 'agronomist'].includes(normalizeRole(context.session[2]));
  useEffect(() => {
    if (!certificate) return;
    let timer: ReturnType<typeof setTimeout>;
    function expire(until: number) {
      const remaining = until - Date.now();
      if (remaining > 0) {
        timer = setTimeout(() => expire(until), Math.min(remaining, 2147483647));
      } else {
        setCertificate(undefined);
        setResult(undefined);
        setError('انتهت صلاحية الشهادة. أعد القراءة.');
      }
    }
    expire(Date.parse(certificate.valid_until));
    return () => clearTimeout(timer);
  }, [certificate]);

  async function read() {
    setBusy(true);
    setResult(undefined);
    setCertificate(undefined);
    setError('');
    try {
      setCertificate(await getCurrentCertificate(context, system, field));
    } catch (err) {
      setError((err as { response?: { status?: number } })?.response?.status === 404 ?
        'لا توجد شهادة سارية متاحة لهذا النظام.' : 'تعذّر التحقق من شهادة الحقل والنظام.');
    } finally {
      setBusy(false);
    }
  }

  async function evaluate(form: HTMLFormElement) {
    if (!certificate || busy) return;
    const data = new FormData(form);
    setBusy(true);
    setResult(undefined);
    setError('');
    try {
      setResult(await previewEligibility(context, certificate, {
        requested_mode: data.get('mode') as Scenario['requested_mode'],
        decision_approved: data.has('decision_approved'), execution_window_valid: data.has('execution_window_valid'),
        adapter_capable: data.has('adapter_capable'), telemetry_fresh: data.has('telemetry_fresh'),
        blocking_alarm: data.has('blocking_alarm'),
      }));
    } catch {
      setCertificate(undefined);
      setError('تعذّر مطابقة التقييم بالشهادة الحالية. أعد القراءة.');
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label="الشهادة والأهلية" className="space-y-3 rounded-lg border p-4">
    <h2 className="font-semibold">شهادة النظام المسجّلة</h2>
    <button type="button" className="rounded border px-3 py-2" disabled={busy} onClick={read}>قراءة الشهادة الحالية</button>
    {error && <p role="alert">{error}</p>}
    {certificate && <>
      <p>{certificate.certificate_id} · النسخة {certificate.commissioning_version} ·
        {certificate.status === 'pass' ? ' اجتياز ' : ' اجتياز مع قيود '}
        حتى {new Date(certificate.valid_until).toLocaleString('ar')}</p>
      <p>الأوضاع المشمولة · {certificate.permitted_execution_modes.join('، ')}</p>
      {certificate.warnings.map(w => <p key={w}>{w}</p>)}
      {canEvaluate && <form onChange={() => setResult(undefined)} onSubmit={e => {
        e.preventDefault();
        void evaluate(e.currentTarget);
      }}>
        <fieldset disabled={busy} className="grid gap-2 sm:grid-cols-2">
          <legend>افتراضات معاينة الأهلية</legend>
          <p className="sm:col-span-2">هذه الفرضيات لا تعتمد قراراً ولا تحفظ تفويضاً ولا ترسل طلب تشغيل.</p>
          <label>وضع المعاينة <select name="mode" required defaultValue="">
            <option value="">اختر الوضع</option>
            <option value="supervised">مراقب</option><option value="automated">آلي</option>
          </select></label>
          {Object.entries(assumptions).map(([name, label]) =>
            <label key={name}><input type="checkbox" name={name} /> {label}</label>)}
          <button className="rounded border px-3 py-2">تقييم الأهلية فقط</button>
        </fieldset>
      </form>}
      {result && <p role="status">{result.execution_allowed ? 'مؤهل وفق الافتراضات. يلزم تفويض مستقل من خدمة القرار.' :
        'محجوب · ' + result.blocking_reasons.map(r => blocks[r] ?? r).join('، ')}</p>}
    </>}
  </section>;
}
