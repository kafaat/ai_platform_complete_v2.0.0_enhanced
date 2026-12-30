import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { useSeasons } from '../hooks/useApi';
import { canAccess } from '../lib/permissions';
import { readIndicatorObservations, type View } from '../services/api/indicatorObservations';

function reading(value: unknown) {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() && Number.isFinite(Number(value))) return Number(value);
  return null;
}

function ObservationList({ fieldId, indicator }: { fieldId: string; indicator: string }) {
  const identity = useAuthSessionQueryIdentity();
  const [view, setView] = useState<View>('observations');
  const [date, setDate] = useState({ season: '', day: '' });
  const seasons = useSeasons(fieldId);
  const active = seasons.data?.filter(s => s.field_id === fieldId && s.status === 'active');
  const season = !seasons.isError && !seasons.isPlaceholderData && active?.length === 1
    ? active[0].season_id : undefined;
  const q = useQuery({
    queryKey: ['indicator-observations', identity, fieldId, season, indicator, view],
    enabled: !!identity && !!season && !!fieldId, retry: false,
    queryFn: async ({ signal }) => {
      if (!season || !identity?.[0] || !fieldId) throw new Error('unavailable');
      return readIndicatorObservations({
        fieldId, indicator, season, tenant: identity[0], view, signal,
        authScope: JSON.stringify([identity[0], String(identity[1])]),
      });
    },
  });
  const showDates = !!season && view === 'observation-timeline' && q.isSuccess && !q.isPlaceholderData;
  const day = showDates && date.season === season ? date.day : '';
  const rows = day ? q.data?.filter(row => row.acquired_at.startsWith(day)) : q.data;
  const dates = new Set(showDates ? q.data.map(row => row.acquired_at.slice(0, 10)) : []);
  // Keep the chosen day explicit after a refresh, even if it has no remaining observation.
  if (day) dates.add(day);
  return (
    <div className="grid gap-2 mt-2 text-sm">
      <label>نوع المشاهدة
        <select className="mx-2 bg-sahool-surface" value={view} onChange={e => setView(e.target.value as View)}>
          <option value="observations">أحدث مشاهدة للحقل</option>
          <option value="observation-timeline">سجل الموسم النشط</option>
        </select>
      </label>
      {showDates && <label>تاريخ الالتقاط
        <select className="mx-2 bg-sahool-surface" value={day} onChange={e => setDate({season, day:e.target.value})}>
          <option value="">كل التواريخ</option>
          {Array.from(dates).sort().reverse().map(d => <option key={d} value={d}>{d}</option>)}
        </select>
      </label>}
      {seasons.isLoading || q.isLoading || q.isPlaceholderData ? <p role="status">جارٍ جلب المشاهدات…</p>
        : !season ? <p>يلزم تحديد موسم نشط واحد.</p>
        : q.isError ? <p role="alert">{q.error.message === 'forbidden' ? 'لا تملك صلاحية قراءة المشاهدات.' : 'تعذّر التحقق من المشاهدات.'}</p>
        : !rows?.length ? <p>لا توجد مشاهدة منشورة لهذا النطاق.</p>
        : <div className="max-h-56 overflow-auto">
            <p>المصدر · indicators-service · {indicator.toUpperCase()} · الموسم {season}</p>
            <ul>{rows.map(row => {
              const coverage = reading(row.observation_quality?.field_coverage_ratio);
              const usable = row.observation_quality?.gate_status === 'passed' && row.summary?.kind === 'continuous';
              return <li key={row.observation_ref} className="border-t border-slate-600 py-1">
                <time dateTime={row.acquired_at}>{row.acquired_at.slice(0, 10)}</time>
                {' · '}{usable && reading(row.summary.mean) !== null
                  ? <>المتوسط {reading(row.summary.mean)} {row.indicator.unit}</>
                  : 'لا قراءة معتمدة للعرض'}
                {' · '}تغطية الحقل {coverage !== null && coverage >= 0 && coverage <= 1 ? `${(coverage * 100).toFixed(1)}٪` : 'غير مقيسة'}
              </li>;
            })}</ul>
          </div>}
    </div>
  );
}

export default function IndicatorObservations({fieldId, indicator}: {fieldId: string; indicator: string}) {
  const identity = useAuthSessionQueryIdentity();
  const [open, setOpen] = useState(false);
  if (!identity || !fieldId || !canAccess(identity[2] ?? undefined, 'spatial-indicators')) return null;
  return (
    <section className="my-3 rounded-lg border border-slate-700 p-3">
      <button type="button" className="font-semibold text-sm" aria-expanded={open}
        onClick={() => setOpen(!open)}>مشاهدات المؤشر المنشورة · {indicator.toUpperCase()}</button>
      {open && <ObservationList fieldId={fieldId} indicator={indicator} key={JSON.stringify([identity, fieldId, indicator])} />}
    </section>
  );
}
