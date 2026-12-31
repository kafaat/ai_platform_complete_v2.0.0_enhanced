import { lazy, Suspense, useState } from 'react';
import { Link } from 'react-router';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { canAccess } from '../lib/permissions';
import { isPageEnabled } from '../lib/featureFlags';
import { pathForPage } from '../lib/routes';

const Tools = lazy(() => import('./FieldServiceTools'));

type Context = { fieldId: string; seasonId?: string | null };

function SetupLink({ fieldId, seasonId }: Context) {
  const session = useAuthSessionQueryIdentity();
  if (!session || !canAccess(session[2] ?? undefined, 'settings') || !isPageEnabled('settings'))
    return <span>اطلب من مسؤول المزرعة تفعيل أدوات تشغيل الحقل.</span>;
  const query = new URLSearchParams({ field_services: fieldId });
  if (seasonId) query.set('season_id', seasonId);
  return (
    <Link className="font-semibold underline" to={pathForPage('settings') + '?' + query}>
      مراجعة ربط خدمات المزرعة لهذا الحقل
    </Link>
  );
}

export default function FieldServicesGate({ fieldId, seasonId }: Context) {
  const options = useFieldIntegrations(fieldId);
  if (options.isPaused) return <p role="status">الاتصال متوقف. ننتظر عودته للتحقق من إعدادات المزرعة.</p>;
  if (options.isLoading) return <p role="status">جارٍ تحميل إعدادات المزرعة…</p>;
  if (options.isError) {
    return <div role="alert">
      تعذّر التحقق من إعدادات الحقل.
      <button type="button" className="mx-2 underline" onClick={() => void options.refetch()}>
        إعادة المحاولة
      </button>
    </div>;
  }
  if (!options.data || options.data.field_id !== fieldId)
    return <p role="status">تعذّر تأكيد الحقل والجلسة الحالية.</p>;
  if (options.data.links?.field_services !== true) return (
    <p className="rounded-xl border p-3 text-sm">
      أدوات تشغيل الحقل غير مفعّلة.{' '}
      {options.data.farm_id && <SetupLink fieldId={fieldId} seasonId={seasonId} />}
    </p>
  );
  // A revoked grant or changed farm must discard the open tool and its forms.
  return <AvailableTools key={JSON.stringify([fieldId, seasonId, options.data.farm_id])} fieldId={fieldId} />;
}

function AvailableTools({ fieldId }: { fieldId: string }) {
  const [open, setOpen] = useState(false);
  return <section className="space-y-3 rounded-xl border p-4" aria-label="أدوات تشغيل الحقل">
    <button type="button" className="rounded-lg border px-4 py-2 font-bold"
      aria-expanded={open} onClick={() => setOpen(v => !v)}>
      {open ? 'إخفاء أدوات تشغيل الحقل' : 'فتح أدوات تشغيل الحقل'}
    </button>
    {open && <Suspense fallback={<p role="status">جارٍ تحميل أدوات الحقل…</p>}>
      <Tools fieldId={fieldId} />
    </Suspense>}
  </section>;
}
