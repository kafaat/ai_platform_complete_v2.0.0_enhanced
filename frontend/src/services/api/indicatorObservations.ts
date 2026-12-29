import { kongApi } from './client';

export type View = 'observations' | 'observation-timeline';
interface Observation {
  field_id: string;
  season_id: string;
  tenant_id: string;
  observation_ref: string;
  acquired_at: string;
  publication_status: string;
  indicator: { code: string; unit?: string };
  observation_quality: { gate_status: string; field_coverage_ratio?: string | number | null };
  summary: { kind: string; mean?: number | string };
}

interface ObservationScope {
  fieldId: string;
  indicator: string;
  tenant: string;
  season: string;
  authScope: string;
  view: View;
  signal: AbortSignal;
}

export async function readIndicatorObservations({
  fieldId, indicator, tenant, season, authScope, view, signal,
}: ObservationScope): Promise<Observation[]> {
  const { data, status } = await kongApi.get(
    `/api/v1/fields/${encodeURIComponent(fieldId)}/indicator-observations/${view}`, {
      signal, expectedAuthScope: authScope,
      params: { season_id: season, indicators: indicator },
      validateStatus: s => [200, 403, 424].includes(s),
    });
  if (status === 403) throw new Error('forbidden');
  if (status === 424) return [];
  const rows: Observation[] = view === 'observations' ? data?.observations : data?.entries;
  if (data?.canonical !== true || data.source !== 'indicators-service' ||
      data.field_id !== fieldId || data.season_id !== season || !Array.isArray(rows) ||
      rows.some(row => row?.tenant_id !== tenant || row.field_id !== fieldId ||
        row.season_id !== season || row.indicator?.code !== indicator)) throw new Error('scope');
  return rows.filter(row => row.publication_status === 'published'
    && typeof row.acquired_at === 'string' && Date.parse(row.acquired_at) <= Date.now());
}
