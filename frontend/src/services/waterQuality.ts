import { getAuthScope } from '../lib/authStorage';
import { WATER_SOURCE_OPTIONS } from '../lib/waterFieldOps';
import { kongApi } from './api/client';

export interface SourceScope {tenant: string; actor: string; field: string}
interface AffectedField {field_id: string; name: string; farm_id: string | null}
export interface WaterSource {
  water_source_id: string;
  name: string;
  source_type: string;
  maximum_allowed_ec_ds_m: string | null;
  project_farm_id: string | null;
  affected_fields: AffectedField[];
  scope_digest: string;
}

export const observationLabels = {
  ec_ds_m: 'التوصيلية EC (dS/m)',
  ph: 'الأس الهيدروجيني pH',
  sar: 'نسبة امتزاز الصوديوم SAR',
  sodium_meq_l: 'الصوديوم (meq/L)',
  calcium_meq_l: 'الكالسيوم (meq/L)',
  magnesium_meq_l: 'المغنيسيوم (meq/L)',
  chloride_mg_l: 'الكلوريد (mg/L)',
  boron_mg_l: 'البورون (mg/L)',
} as const;
export type Observation = keyof typeof observationLabels;
export type Measurement = {sampled_at: string; quality: 'measured'} & Partial<Record<Observation, string>>;

const text = (s: unknown) => typeof s === 'string' && !!s.trim();
const uuid = (s: unknown) => typeof s === 'string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(s);
const auth = (s: SourceScope) => JSON.stringify([s.tenant, s.actor]);

function validSource(item: WaterSource, field: string) {
  const limit = item?.maximum_allowed_ec_ds_m;
  return uuid(item?.water_source_id) && text(item.name) &&
    WATER_SOURCE_OPTIONS.some(s => s.key === item.source_type) &&
    (item.project_farm_id === null || text(item.project_farm_id)) &&
    (limit === null || (typeof limit === 'string' && /^\d+(?:\.\d+)?$/.test(limit) && Number.isFinite(Number(limit)))) &&
    typeof item.scope_digest === 'string' && /^[a-f0-9]{64}$/.test(item.scope_digest) &&
    Array.isArray(item.affected_fields) && item.affected_fields.every(f =>
      text(f?.field_id) && text(f.name) && (f.farm_id === null || text(f.farm_id))) &&
    item.affected_fields.some(f => f.field_id === field) &&
    new Set(item.affected_fields.map(f => f.field_id)).size === item.affected_fields.length;
}

export async function measurementSources(scope: SourceScope, signal: AbortSignal): Promise<WaterSource[] | null> {
  const expectedAuthScope = auth(scope);
  const current = () => !signal.aborted && getAuthScope() === expectedAuthScope;
  if (!current() || !text(scope.field)) return null;
  try {
    const {data, status} = await kongApi.get(
      `/api/v1/fields/${encodeURIComponent(scope.field)}/water-ledger`,
      {params: {view: 'measurement_sources'}, signal, expectedAuthScope},
    );
    if (!current() || status !== 200 || data?.field_id !== scope.field || data.actor_id !== scope.actor ||
        data.tenant_id !== scope.tenant || !Array.isArray(data.sources) ||
        !data.sources.every((row: WaterSource) => validSource(row, scope.field)) ||
        new Set(data.sources.map((row: WaterSource) => row.water_source_id)).size !== data.sources.length) return null;
    return data.sources;
  } catch { return null; }
}

export function aboveLimit(source: WaterSource, sample: Measurement) {
  return source.maximum_allowed_ec_ds_m !== null && sample.ec_ds_m !== undefined &&
    Number(sample.ec_ds_m) > Number(source.maximum_allowed_ec_ds_m);
}

export type MeasurementResult =
  | {state: 'recorded'; sampleId: string}
  | {state: 'denied' | 'changed' | 'invalid' | 'unknown'};

export async function recordMeasurement(scope: SourceScope, source: WaterSource, sample: Measurement,
  key: string, signal: AbortSignal): Promise<MeasurementResult> {
  const expectedAuthScope = auth(scope);
  const current = () => !signal.aborted && getAuthScope() === expectedAuthScope;
  if (!current()) return {state: 'denied'};
  if (!validSource(source, scope.field) || !uuid(key)) return {state: 'invalid'};
  const above_limit = aboveLimit(source, sample);
  try {
    const {status, data} = await kongApi.post(
      `/api/v1/irrigation/water-sources/${encodeURIComponent(source.water_source_id)}/quality-samples`,
      {field_id: scope.field, expected_scope_digest: source.scope_digest, ec_unit: 'dS/m', above_limit, sample},
      {headers: {'Idempotency-Key': key}, signal, expectedAuthScope,
        validateStatus: code => [200, 201, 401, 403, 404, 409, 422].includes(code)},
    );
    if (!current() || status === 401 || status === 403) return {state: 'denied'};
    if (status === 409 && data?.detail?.code === 'idempotency_conflict') return {state: 'unknown'};
    if (status === 404 || status === 409) return {state: 'changed'};
    if (status === 422) return {state: 'invalid'};
    const expected = Object.keys(observationLabels).filter(k => k in sample);
    if (![200, 201].includes(status) || !uuid(data?.sample_id) || data.field_id !== scope.field ||
        data.scope_digest !== source.scope_digest || data.water_source_id !== source.water_source_id ||
        data.quality !== 'measured' || data.decision_grade !== false || data.pending_second_approval !== false ||
        data.above_limit !== above_limit || Date.parse(data.sampled_at) !== Date.parse(sample.sampled_at) ||
        !Array.isArray(data.observed) || expected.length !== data.observed.length ||
        !expected.every(k => data.observed.includes(k))) return {state: 'unknown'};
    return {state: 'recorded', sampleId: data.sample_id};
  } catch { return {state: 'unknown'}; }
}
