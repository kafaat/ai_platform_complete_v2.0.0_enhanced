import { useEffect, useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { getFieldIntegrations } from '../services/api/fieldOperating';
import { publishProjectGraph, type ProjectAssets } from '../services/api/irrigationCommissioning';

const labels: Record<keyof ProjectAssets, string> = {
  project_id: 'المشروع', machine_id: 'الآلة', pump_id: 'المضخة',
  controller_id: 'المتحكم', package_id: 'حزمة الرش', energy_system_id: 'نظام الطاقة',
};
const assetKeys = Object.keys(labels) as (keyof ProjectAssets)[];
const validId = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;

export function IrrigationGraphPublication({ field }: { field: string }) {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  if (!field || !context) return null;
  return <Publish key={JSON.stringify([context.session, field])} field={field} context={context} />;
}

function Publish({ field, context }: { field: string; context: InspectionScope }) {
  const [allowed, setAllowed] = useState(false);
  const [values, setValues] = useState<Partial<ProjectAssets>>({});
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState('');
  const [error, setError] = useState('');
  const pending = useRef<{ assets: ProjectAssets; key: string } | null>(null);
  const lock = useRef<symbol | null>(null);
  const reading = useRef<AbortController | null>(null);
  useEffect(() => () => reading.current?.abort(), []);

  async function submit() {
    if (lock.current || receipt) return;
    const operation = Symbol();
    lock.current = operation;
    const request = new AbortController();
    reading.current = request;
    setBusy(true);
    setError('');
    try {
      const access = await getFieldIntegrations(field, null, null, {
        tenant: context.scope, signal: request.signal, expectedAuthScope: context.authScope,
      });
      if (request.signal.aborted) return;
      if (access.links.graph !== true) {
        setAllowed(false);
        setError('النشر غير متاح. راجع ربط المزرعة وصلاحية إدارة الري.');
        return;
      }
      if (!allowed) { setAllowed(true); return; }
      if (!assetKeys.every(key => validId.test(values[key] ?? ''))) {
        setError('أدخل معرّفات UUID الستة من سجل المشروع.');
        return;
      }
      pending.current ??= { assets: values as ProjectAssets, key: crypto.randomUUID() };
      const result = await publishProjectGraph(context, field, pending.current.assets, pending.current.key);
      if (request.signal.aborted) return;
      setReceipt(`حُفظ التقييم · ${result.status} · ${result.digest}`);
    } catch (failure) {
      if (request.signal.aborted) return;
      const status = (failure as { response?: { status?: number } })?.response?.status;
      if (pending.current && (status === 404 || status === 422)) {
        pending.current = null;
        setError('راجع المشروع ومكونات الحقل أو الموسم الفعّال. لم تتوفر بيانات النشر.');
        return;
      }
      setError(pending.current
        ? 'لم يتأكد الحفظ. استخدم المفتاح نفسه لاسترداد النتيجة قبل أي نشر آخر.'
        : 'تعذر التحقق من إعدادات الحقل.');
    } finally {
      if (reading.current === request) reading.current = null;
      if (lock.current === operation) {
        lock.current = null;
        if (!request.signal.aborted) setBusy(false);
      }
    }
  }

  return <section dir="rtl" className="space-y-3 rounded border p-4">
    <h3 className="font-semibold">رسم قدرة مشروع الري</h3>
    <p className="text-sm">الحقل {field} · يحفظ تقييم الأصول دون إصدار شهادة أو أمر تشغيل.</p>
    {allowed && <div className="grid gap-3 sm:grid-cols-2">
      {assetKeys.map(key => <label key={key}>{labels[key]}
        <input className="block w-full rounded border bg-transparent p-2" dir="ltr"
          placeholder="UUID" value={values[key] ?? ''} disabled={busy || Boolean(pending.current)}
          onChange={e => setValues({ ...values, [key]: e.target.value.trim().toLowerCase() })} />
      </label>)}
    </div>}
    {receipt ? <p className="break-all" role="status">{receipt}</p> :
      <button type="button" className="rounded bg-emerald-800 px-3 py-2 text-white"
        disabled={busy} onClick={() => void submit()}>
        {!allowed ? 'التحقق من إتاحة النشر' : pending.current ? 'استرداد نتيجة النشر' : 'نشر تقييم الأصول'}
      </button>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
