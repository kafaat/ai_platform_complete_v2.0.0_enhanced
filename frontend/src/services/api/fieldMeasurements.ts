import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';
import { kongApi } from './client';

export type Mode = 'auto' | 'manual' | 'disabled';
export type Values = Record<string, number | string>;
export interface Component {
  key: string;
  label_ar: string;
  unit: string;
  kind: 'number' | 'integer' | 'choice';
  min?: number | null;
  max?: number;
  exclusive_min?: boolean;
  choices?: { value: string; label_ar: string }[];
}
export interface Definition {
  code: string;
  name_ar: string;
  group: string;
  source: string;
  ground_truth: string;
  unit: string;
  max_age_seconds: number;
  derived_from: string | null;
  components: Component[];
  note?: string;
  usage: 'field' | 'district_context' | 'spatial_prior';
  guidance_ar?: string;
}
type Status = 'available' | 'missing' | 'disabled' | 'invalid' | 'unavailable' | 'stale';
interface Fact {
  binding_id?: string;
  bound_device_id?: string;
  bound_certificate?: string;
  mode: Mode;
  status: Status;
  source: 'auto' | 'manual' | 'derived' | null;
  source_ref: string | null;
  observed_at: string | null;
  values: Values | null;
  automatic_supported: boolean;
  automatic_status: Status | 'unsupported';
}
export interface Reading {
  id: string;
  values: Values;
  observed_at: string;
  evidence_ref: string;
  submitted_by: string;
  status: 'pending' | 'approved' | 'rejected';
  reviewed_by: string | null;
  review_note: string | null;
}
interface Stored {
  mode: Mode;
  pending: Reading | null;
  approved: Reading | null;
  latest: Reading | null;
}
export type ConnectorKind = 'signed' | 'station' | 'soil';
export type ConnectorOption = {kind: ConnectorKind; types: string[]; max_minutes: number};
export type Calibration = Record<'low'|'high'|'standard_low'|'standard_high'|'check'|'standard_check'|'tolerance', number>;
export interface ConnectorProfile {
  device_id: string; certificate: string; valid_from: string; valid_until: string; max_minutes: number;
  depth_from_cm?: number; depth_to_cm?: number;
  channel?: string; raw_unit?: string; calibration?: Calibration;
}
export interface ConnectorBinding {
  id: string; profile: ConnectorProfile & {kind: ConnectorKind}; status: 'pending'|'approved'|'rejected'|'invalid';
  submitted_by: string; key_ready?: boolean; sampled_at?: string | null; review_note: string | null;
}
interface Workspace {
  connector_options?: Partial<Record<string, ConnectorOption>>;
  bindings?: Partial<Record<string, ConnectorBinding>>;
  devices?: {device_id:string;name:string;type:string;last_seen_at:string|null}[];
  field_id: string;
  tenant_id: string;
  actor_id: string;
  season_id: string | null;
  scope_digest: string;
  can_configure: boolean;
  can_submit: boolean;
  can_review: boolean;
  reviewable_codes: string[];
  catalog: Definition[];
  stored: Partial<Record<string, Stored>>;
  facts: Record<string, Fact>;
}
export type Measurements = Workspace & { invalidCount: number };
export type Change =
  | {action:'bind'; profile: ConnectorProfile}
  | {action:'review_binding'; binding_id:string; decision:'approved'|'rejected'; review_note:string}
  | {action:'unbind'; binding_id:string}
  | {action: 'configure'; mode: Mode}
  | {action: 'submit'; observed_at: string; values: Values; evidence_ref: string}
  | {action: 'review'; reading_id: string; decision: 'approved' | 'rejected'; review_note: string};
export type MeasurementCommand = Change & {
  request_id: string;
  field_id: string;
  season_id: string;
  scope_digest: string;
  code: string;
};

const text = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const object = (v: unknown) => !!v && typeof v === 'object' && !Array.isArray(v);
const statuses = ['available', 'missing', 'disabled', 'invalid', 'unavailable', 'stale'];
function validValues(def: Definition, v: Values | null) {
  return v !== null && object(v) && def.components.every(c => c.kind === 'choice'
    ? c.choices?.some(o => o.value === v[c.key]) : Number.isFinite(v[c.key])) &&
    Object.keys(v).every(k => def.components.some(c => c.key === k) ||
      (def.code === 'G2' && k === 'moisture_pct' && Number.isFinite(v[k])));
}

// Legacy workspaces reported the default as auto even without an automatic adapter.
export function effectiveMode(def: Definition, fact: Fact, mode: Mode = fact.mode): Mode {
  return mode === 'auto' && !def.derived_from && !fact.automatic_supported ? 'manual' : mode;
}

function usable(def: Definition, fact: Fact, stored?: Stored) {
  if (!text(def.name_ar) || !text(def.group) || !text(def.source) || !text(def.unit) || !text(def.ground_truth) ||
      (def.guidance_ar != null && typeof def.guidance_ar !== 'string') || (def.note != null && !text(def.note)) ||
      !Number.isFinite(def.max_age_seconds) || !(def.max_age_seconds > 0) ||
      !(def.derived_from === null || text(def.derived_from)) ||
      !Array.isArray(def.components) || !def.components.length ||
      !def.components.every(c => text(c?.key) && text(c.label_ar) && text(c.unit) &&
        (c.kind === 'number' || c.kind === 'integer' ||
          (c.kind === 'choice' && Array.isArray(c.choices) && c.choices.length &&
            c.choices.every(o => text(o?.value) && text(o.label_ar)))))) return false;
  if (!fact || !statuses.includes(fact.status) || typeof fact.automatic_supported !== 'boolean' ||
      effectiveMode(def, fact) !== effectiveMode(def, fact, stored?.mode ?? 'auto') ||
      (fact.source === 'auto' && !fact.automatic_supported) ||
      !(statuses.includes(fact.automatic_status) || fact.automatic_status === 'unsupported')) return false;
  if (fact.status === 'available' && (!fact.source || !['manual', 'auto', 'derived'].includes(fact.source) ||
      !validValues(def, fact.values) || !text(fact.source_ref) || !text(fact.observed_at) || !Number.isFinite(Date.parse(fact.observed_at)))) return false;
  if (stored === undefined) return true;
  const valid = (r: Reading) => text(r?.id) && text(r.submitted_by) && validValues(def, r.values) &&
    text(r.evidence_ref) && Number.isFinite(Date.parse(r.observed_at)) &&
    ['pending', 'approved', 'rejected'].includes(r.status) && (r.review_note === null || text(r.review_note)) &&
    (r.reviewed_by === null || text(r.reviewed_by));
  return ['auto', 'disabled', 'manual'].includes(stored?.mode) &&
    (stored.pending === null || (valid(stored.pending) && stored.pending.status === 'pending')) &&
    (stored.latest === null || valid(stored.latest)) &&
    (stored.approved === null || (valid(stored.approved) && stored.approved.status === 'approved'));
}

export async function loadMeasurements(context: InspectionScope, field: string, signal: AbortSignal): Promise<Measurements> {
  assertInspectionSession(context);
  const {status, data} = await kongApi.get<Workspace>(
    `/api/v1/fields/${encodeURIComponent(field)}/workspace`,
    {params: {section: 'measurements'}, signal, expectedAuthScope: context.authScope, timeout: 30_000},
  );
  assertInspectionSession(context);
  if (status !== 200 || data?.field_id !== field || data.tenant_id !== context.scope ||
      data.actor_id !== String(context.session[1]) || !(data.season_id === null || text(data.season_id)) ||
      (data.season_id && !/^[a-f0-9]{64}$/.test(data.scope_digest)) || !Array.isArray(data.reviewable_codes) ||
      [data.can_submit, data.can_configure, data.can_review].some(v => typeof v !== 'boolean') ||
      !Array.isArray(data.catalog) || !object(data.stored) || !object(data.facts)) {
    throw new Error('Measurement scope unavailable');
  }
  // Quarantine malformed rows without suppressing other tools or guessing a missing value.
  const catalog = data.catalog.filter(def => text(def?.code) &&
    data.catalog.filter(c => c?.code === def.code).length === 1 &&
    usable(def, data.facts[def.code], data.stored[def.code]));
  return {...data, catalog, invalidCount: data.catalog.length - catalog.length};
}

export type Outcome = 'saved' | 'changed' | 'denied' | 'invalid' | 'unknown';
export async function submitMeasurement(
  context: InspectionScope, measurement: MeasurementCommand, signal: AbortSignal,
): Promise<Outcome> {
  try {
    assertInspectionSession(context);
    const {status, data} = await kongApi.post('/api/v1/observations', {measurement}, {
      expectedAuthScope: context.authScope, signal, timeout: 30_000,
      validateStatus: s => [200, 201, 401, 403, 404, 409, 422].includes(s),
    });
    assertInspectionSession(context);
    if (status === 401 || status === 403) return 'denied';
    if (status === 404 || status === 409) return 'changed';
    if (status === 422) return 'invalid';
    return (status === 200 || status === 201) && data?.code === measurement.code &&
      data.action === measurement.action && data.request_id === measurement.request_id ? 'saved' : 'unknown';
  } catch {
    // Do not create another write on timeout. A retry must reuse the entire command.
    return 'unknown';
  }
}
