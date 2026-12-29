import { useState } from 'react';
import { indicators, observedMean, useIndicatorObservations, utcDay, type IndicatorView } from '../hooks/useIndicatorObservations';

export default function IndicatorObservations({ fieldId, seasonId }: {
  fieldId: string; seasonId?: string | null;
}) {
  const [indicator, setIndicator] = useState('ndvi');
  const [view, setView] = useState<IndicatorView>('observation-timeline');
  const { data, message, retry, canRetry } = useIndicatorObservations(fieldId, seasonId, indicator, view);
  return (
    <section aria-label="مشاهدات الموسم" className="rounded-2xl border border-slate-800 bg-slate-950/70 p-5">
      <h3 className="mb-3 font-semibold text-slate-100">مشاهدات الموسم {seasonId}</h3>
      <div className="flex flex-wrap gap-3 text-sm text-slate-200">
        <label>المؤشر <select className="rounded bg-slate-800 p-2" value={indicator} onChange={e => setIndicator(e.target.value)}>
          {indicators.map(code => <option key={code} value={code}>{code.toUpperCase()}</option>)}
        </select></label>
        <label>العرض <select className="rounded bg-slate-800 p-2" value={view} onChange={e => setView(e.target.value as IndicatorView)}>
          <option value="observation-timeline">الخط الزمني</option>
          <option value="observations">أحدث مشاهدة</option>
        </select></label>
        {canRetry && <button type="button" className="text-emerald-300" onClick={() => void retry()}>تحديث المشاهدات</button>}
      </div>
      <div aria-live="polite" className="mt-3 text-sm text-slate-300">
        {message || (data && <>
          <p>المصدر {data.source}</p>
          <ul className="max-h-64 overflow-auto">
            {data.rows.map(row => {
              const value = observedMean(row, view);
              const state = row.publication_status;
              return <li key={row.observation_ref} className="flex flex-wrap justify-between gap-3 border-b border-slate-800 py-2 last:border-b-0">
                <time dir="ltr" dateTime={row.acquired_at}>{utcDay(row.acquired_at)}</time>
                <span>{state === 'published' ? 'منشورة' : state === 'superseded' ? 'تاريخية' : 'غير منشورة'}</span>
                <span>{value === null ? 'القياس غير متاح أو لم يجتز الجودة' : 'اجتازت الجودة'}</span>
                {value !== null && <bdi>{value} {row.indicator.unit}</bdi>}
              </li>;
            })}
          </ul>
        </>)}
      </div>
    </section>
  );
}
