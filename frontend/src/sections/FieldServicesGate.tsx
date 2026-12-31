import { lazy, Suspense, useState } from 'react';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';

const Tools = lazy(() => import('./FieldServiceTools'));

export default function FieldServicesGate({ fieldId }: { fieldId: string }) {
  const [open, setOpen] = useState(false);
  const options = useFieldIntegrations(fieldId);
  const configured = options.data?.field_id === fieldId && options.data.links?.field_services === true;
  if (options.isLoading) return <p role="status">جارٍ تحميل إعدادات المزرعة…</p>;
  if (options.isError) {
    return <div role="alert">
      تعذّر التحقق من إعدادات الحقل.
      <button type="button" className="mx-2 underline" onClick={() => void options.refetch()}>
        إعادة المحاولة
      </button>
    </div>;
  }
  if (!configured) return (
    <p className="rounded-xl border p-3 text-sm">
      لإظهار أدوات تشغيل الحقل، فعّلها من الإعدادات الزراعية ضمن «ربط خدمات المزرعة».
    </p>
  );
  return <section className="space-y-3 rounded-xl border p-4" aria-label="أدوات تشغيل الحقل">
    <button type="button" className="rounded-lg border px-4 py-2 font-bold"
      aria-expanded={open} onClick={() => setOpen(v => !v)}>
      {open ? 'إخفاء أدوات تشغيل الحقل' : 'فتح أدوات تشغيل الحقل'}
    </button>
    {open && <Suspense fallback={<p role="status">جارٍ تحميل أدوات الحقل…</p>}>
      <Tools key={fieldId} fieldId={fieldId} />
    </Suspense>}
  </section>;
}
