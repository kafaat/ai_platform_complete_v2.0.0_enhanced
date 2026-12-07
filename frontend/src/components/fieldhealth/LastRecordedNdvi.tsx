import { acquisitionUtcDay } from '../../lib/dates';

type CurrentReading = {
  field_id?: string; real_data?: boolean; available?: boolean;
  ndvi?: { current?: number | null }; acquisition_date?: string | null;
};

function isTransient(error: unknown) {
  const err = error as { response?: { status?: number; data?: { detail?: { code?: string } } } };
  const status = err?.response?.status;
  return status == null || status >= 500 || (status === 424 &&
    err.response?.data?.detail?.code === 'RASTER_DEPENDENCY_UNAVAILABLE');
}

/** Identifies the observation actually shown. Retrieval/refresh time is never an acquisition. */
export default function LastRecordedNdvi({ fieldId, reading, error, now = Date.now() }: {
  fieldId: string; reading?: CurrentReading | null; error?: unknown; now?: number;
}) {
  const value = reading?.ndvi?.current;
  const stamp = typeof reading?.acquisition_date === 'string' ? reading.acquisition_date.trim() : undefined;
  const day = acquisitionUtcDay(stamp);
  // A date-only capture has day precision. For timestamps also reject a future
  // instant on the same UTC day (including an offset crossing midnight).
  const normalized = stamp?.replace(' ', 'T');
  const instant = normalized && day
    ? Date.parse(normalized.length === 10 ? day + 'T00:00:00Z' :
        normalized + (/(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized) ? '' : 'Z'))
    : NaN;
  const valid = reading?.real_data === true && reading.available === true &&
    reading.field_id === fieldId && typeof value === 'number' && Number.isFinite(value) &&
    value >= -1 && value <= 1 && day && Number.isFinite(instant) && instant <= now &&
    (!error || isTransient(error));
  return (
    <div className="col-span-2 rounded-lg px-2 py-1.5 text-center" role="status" aria-label="آخر رصد لمؤشر NDVI">
      {valid ? <>
        <strong dir="ltr">NDVI {value.toFixed(3)}</strong>
        <div className="text-xs">آخر رصد صالح: <time dateTime={stamp}>{day}</time> (UTC)</div>
        <div className="text-xs">عمر الرصد بالأيام التقويمية: {Math.floor(now / 86400000) - Math.floor(instant / 86400000)}</div>
        {Boolean(error) && <div className="text-xs">تعذّر تحديث القراءة؛ المعروض آخر رصد محفوظ.</div>}
      </> : <span>لا توجد قراءة NDVI موثّقة للعرض.</span>}
    </div>
  );
}
