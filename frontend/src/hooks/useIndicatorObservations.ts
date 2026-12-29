import { useQuery } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity } from './useAuth';
import { getAuthScope } from '../lib/authStorage';
import { kongApi } from '../services/api/client';

export type IndicatorView = 'observations' | 'observation-timeline';
export const indicators = ['ndvi', 'ndmi', 'ndre', 'msavi'] as const;

interface Observation {
  tenant_id: string;
  field_id: string;
  season_id: string;
  observation_ref: string;
  acquired_at: string;
  indicator: { code: string; unit?: string };
  publication_status: string;
  observation_quality?: { gate_status?: string };
  summary?: { kind: string; mean?: number | string | null };
}
interface Bundle {
  canonical: boolean;
  field_id: string;
  season_id: string;
  source: string;
  observation_source?: string;
  observation_sources?: Record<string, string>;
  entries?: Observation[];
  observations?: Observation[];
  unreadable_dates?: unknown[];
}

// Raster timelines are keyed by UTC calendar day. Latest observations retain the capture time.
export function utcDay(acquired: string) {
  return new Date(acquired).toISOString().slice(0, 10);
}

export function useIndicatorObservations(
  field: string, season: string | null | undefined, indicator: string, view: IndicatorView,
) {
  const identity = useAuthSessionQueryIdentity();
  const scope = identity ? JSON.stringify([identity[0], String(identity[1])]) : null;
  const allowed = Boolean(field && season && identity && scope === getAuthScope());
  const query = useQuery({
    queryKey: ['indicator-observations', identity, field, season, indicator, view],
    enabled: allowed, retry: false, gcTime: 0, staleTime: 0, refetchOnMount: 'always',
    queryFn: async ({ signal }) => {
      if (!allowed || !identity || !['observations', 'observation-timeline'].includes(view) ||
          !indicators.some(item => item === indicator)) throw new Error('invalid view');
      async function load(mode: IndicatorView) {
        if (signal.aborted || scope !== getAuthScope()) throw new Error('session changed');
        const { data } = await kongApi.get<Bundle>(
          `/api/v1/fields/${encodeURIComponent(field)}/indicator-observations/${mode}`,
          { signal, params: { season_id: season, indicators: indicator } },
        );
        const rows = mode === 'observations' ? data.observations : data.entries;
        if (signal.aborted || scope !== getAuthScope() || data.canonical !== true ||
            data.field_id !== field || data.season_id !== season || !Array.isArray(rows) ||
            rows.some(row => row.field_id !== field || row.season_id !== season ||
              row.tenant_id !== identity?.[0] || row.indicator.code.toLowerCase() !== indicator ||
              !row.observation_ref || !Number.isFinite(Date.parse(row.acquired_at)))) {
          throw new Error('unexpected observation scope');
        }
        const source = data.observation_source ?? data.observation_sources?.[indicator] ?? data.source;
        if (!source || typeof source !== 'string') throw new Error('missing source');
        return { source, rows, gaps: data.unreadable_dates?.length ?? 0 };
      }
      // Only the timeline resolves sowing/end dates. A latest raster alone may be outside them.
      const history = await load('observation-timeline');
      if (view === 'observation-timeline') return history;
      const latest = await load('observations');
      const published = history.rows.filter(r => r.publication_status === 'published');
      if (published.length !== 1 || latest.rows.length !== 1 ||
          utcDay(published[0].acquired_at) !== utcDay(latest.rows[0].acquired_at) ||
          published[0].indicator.unit !== latest.rows[0].indicator.unit ||
          published[0].observation_quality?.gate_status !== 'passed') {
        throw new Error('outside season or unavailable');
      }
      return { ...latest, gaps: history.gaps + latest.gaps };
    },
  });
  const status = (query.error as { response?: { status?: number } } | null)?.response?.status;
  const message = !season ? 'اختر موسماً لعرض المشاهدات.' : !allowed ? 'يلزم تسجيل الدخول.'
    : query.isFetching ? 'جارٍ تحميل المشاهدات…'
    : status === 424 ? 'تعذّر الحصول على قياس موثوق لهذا المؤشر.'
    : status === 404 ? 'الحقل أو الموسم غير موجود.'
    : status === 409 ? 'تواريخ الموسم غير مكتملة.'
    : status === 401 || status === 403 ? 'لا تملك صلاحية قراءة المشاهدات.'
    : status === 422 || query.error?.message === 'invalid view' ? 'عرض المؤشر غير صالح.'
    : query.error?.message === 'outside season or unavailable' ? 'لا توجد مشاهدة حديثة مطابقة للموسم والجودة.'
    : query.isError || query.isPaused ? 'خدمة المشاهدات غير متاحة.'
    : query.data?.gaps ? 'توجد تواريخ تعذرت قراءتها. عُلّق عرض القيم.'
    : !query.data?.rows.length ? 'لا توجد مشاهدات لهذا الموسم.' : null;
  return { message, data: message ? undefined : query.data, retry: query.refetch,
    canRetry: allowed && !query.isFetching };
}

export function observedMean(row: Observation, view: IndicatorView) {
  if (row.publication_status !== 'published' &&
      !(view === 'observation-timeline' && row.publication_status === 'superseded')) return null;
  if (row.observation_quality?.gate_status !== 'passed' || row.summary?.kind !== 'continuous') return null;
  const value = row.summary.mean;
  if (typeof value !== 'number' && !(typeof value === 'string' && value.trim())) return null;
  return Number.isFinite(Number(value)) ? String(value) : null;
}
