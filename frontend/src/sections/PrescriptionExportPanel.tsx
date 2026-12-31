import { useEffect, useRef, useState } from 'react';
import { Button } from '../components/ds';
import { getAuthScope } from '../lib/authStorage';
import type { SavedPrescription } from '../services/api/fieldDetail';
import { controllerChoices, getControllerPackage, type ControllerProfile } from '../services/api/prescriptionExports';

function failure(error: unknown): string {
  const status = (error as {response?: {status?: number}})?.response?.status;
  switch (status) {
    case 403: return 'صلاحية إدارة المعدات غير متاحة لهذه الجلسة.';
    case 404: return 'تعذّر العثور على الحقل أو الوصفة أو ملف التحكم. حدّث القائمة.';
    case 409: return 'تغيّر ملف التحكم أو تعذّر التحقق من الموسم. حمّل الملفات وراجع الاختيار.';
    case 422: return 'راجع وحدات المعدلات وأساس المنتج وتوافق ملف التحكم.';
    case 503: return 'خدمة التصدير غير متاحة مؤقتًا.';
    default: return 'تعذّر التحقق من استجابة الخادم. لم يُنزّل أي ملف.';
  }
}

export function PrescriptionExportPanel({rx, scope}: {rx: SavedPrescription; scope: string}) {
  const [profiles, setProfiles] = useState<ControllerProfile[] | null>(null);
  const [profileId, setProfileId] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [receipt, setReceipt] = useState<{artifactId: string; checksum: string} | null>(null);
  const action = useRef<AbortController | null>(null);
  useEffect(() => () => action.current?.abort(), []);
  const profile = profiles?.find(p => p.profile_id === profileId);
  const unit = rx.zones[0]?.unit;
  const ref = rx.zones[0]?.product_ref?.trim();
  const missingBasis = rx.product_type === 'fertility' && (!ref ||
    rx.zones.some(z => z.rate_basis !== 'product' || z.product_ref?.trim() !== ref ||
      z.product_grade_pct !== rx.zones[0].product_grade_pct));
  const invalid = !unit || rx.zones.some(z => !Number.isFinite(z.rate) || z.rate < 0 || z.unit !== unit);
  const incompatible = !!profile && profile.supported_units.length > 0 && !profile.supported_units.includes(unit);

  async function request(mode: 'list' | 'create' | 'download') {
    if (action.current || (mode === 'create' && (!profile || incompatible || missingBasis || invalid))) return;
    if (getAuthScope() !== scope) {
      setMessage('تغيّرت الجلسة. افتح الوصفة مجددًا.');
      return;
    }
    const controller = new AbortController();
    action.current = controller;
    const ctx = { fieldId: rx.field_id, prescriptionId: rx.prescription_id, expectedAuthScope: scope,
      signal: controller.signal };
    const current = () => !ctx.signal.aborted && scope === getAuthScope();
    setBusy(true);
    setMessage('');
    try {
      if (mode === 'list') {
        setProfiles(null);
        setProfileId('');
        setReceipt(null);
        const result = await controllerChoices(ctx);
        if (current()) setProfiles(result);
        return;
      }
      const choice = mode === 'download' ? receipt : profile;
      if (!choice) return;
      const result = await getControllerPackage(ctx, choice);
      if (!current()) return;
      if (mode === 'download' && result.checksum !== receipt?.checksum) throw new Error('Package changed');
      const url = URL.createObjectURL(result.blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'TASKDATA.zip';
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setReceipt({artifactId: result.artifactId, checksum: result.checksum});
    } catch (error) {
      if (current()) {
        setMessage(failure(error));
        if (mode === 'create') { setProfiles(null); setProfileId(''); }
      }
    } finally {
      if (action.current === controller && !ctx.signal.aborted) { action.current = null; setBusy(false); }
    }
  }
  return <section aria-label="تصدير ISOXML" className="space-y-3 rounded-xl border p-3 text-sm">
    <strong>حزمة ISOXML للمعدّة</strong>
    <p>تُحفظ نسخة على الخادم عند إنشاء الحزمة. التنزيل لا يرسل أمرًا إلى المعدّة.</p>
    {missingBasis || invalid ? <p role="status">{missingBasis
      ? 'تحتاج وصفة التسميد إلى مرجع منتج واحد ومعدلات محسوبة على كتلة المنتج.'
      : 'راجع المعدلات ووحّد وحدات المناطق قبل التصدير.'}</p> : <>
      <Button full={false} tone="gold" disabled={busy} onClick={() => void request('list')}>
        {profiles ? 'تحديث ملفات التحكم' : 'تحميل ملفات التحكم'}
      </Button>
      {profiles?.length === 0 && <p role="status">لا توجد ملفات تحكم نشطة تدعم ISOXML.</p>}
      {!!profiles?.length && <label className="block">ملف التحكم
        <select className="block w-full rounded border p-2" value={profileId} disabled={busy}
          onChange={e => { setProfileId(e.target.value); setReceipt(null); setMessage(''); }}>
          <option value="">اختر ملفًا محفوظًا</option>
          {profiles.map(p => <option key={p.profile_id} value={p.profile_id}>
            {p.vendor} · {p.controller_model} · TC {p.task_controller_version} · {p.profile_id}
          </option>)}
        </select>
      </label>}
      {profile && <div className="space-y-2">
        <p>الحقل {rx.field_id} · الوصفة {rx.name} · {rx.zones.length} مناطق · {unit}{ref && ' · ' + ref}</p>
        {incompatible ? <p role="alert">هذا الملف لا يدعم وحدة الوصفة. الوحدات المتاحة {profile.supported_units.join('، ')}</p>
          : receipt ? <>
            <p role="status" className="break-all">تم التحقق من الحزمة {receipt.artifactId}</p>
            <details><summary>بصمة SHA-256</summary><code className="break-all">{receipt.checksum}</code></details>
            <Button disabled={busy} onClick={() => void request('download')}>إعادة تنزيل الحزمة المحفوظة</Button>
          </> : <Button disabled={busy} onClick={() => void request('create')}>تأكيد إنشاء حزمة ISOXML وتنزيلها</Button>}
      </div>}
    </>}
    {busy && <p role="status">جارٍ التحقق…</p>}
    {message && <p role="alert">{message}</p>}
  </section>;
}
