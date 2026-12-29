import { kongApi } from './client';
import { getAuthScope } from '../../lib/authStorage';
import { waterRequestKey } from '../../lib/waterFieldOps';

export interface FieldSources {
  field_id: string;
  farm_id: string;
  revision: string;
  can_manage: boolean;
  can_sample: boolean;
  can_approve: boolean;
  scheduled_change: boolean;
  salinity_blocker: string | null;
  verdicts: {
    water_source_id: string; water_quality_sample_id: string | null; sampled_at: string | null;
    status: string; blocking_reasons: string[]; water_ec_ds_m: number | null;
    maximum_allowed_ec_ds_m: number | null;
  }[];
  pending: {
    source_id: string; sample_id: string; sampled_at: string; independent: boolean;
    observed: Record<string, number>; risks: string[]; quality: string; laboratory: string; report_ref: string;
  }[];
  sources: {
    source_id: string; name: string; source_type: string; selectable: boolean;
    maximum_allowed_ec_ds_m: number | null; lifecycle_state: string;
  }[];
  assignments: {
    source_id: string; priority: number; mixing_ratio: number | null;
    valid_from: string; valid_to: string | null;
  }[];
}
type SourceCommand =
  | { source_action: 'register'; name: string; source_type: string; maximum_allowed_ec_ds_m: string; limit_ref: string }
  | { source_action: 'replace_mix'; expected_revision: string; sources: { source_id: string; mixing_ratio: number }[] };
export interface Attempt { body: string; key: string }

export function waterAttempt(ref: { current: Attempt | null }, body: unknown) {
  const encoded = JSON.stringify(body);
  if (ref.current?.body !== encoded) ref.current = { body: encoded, key: waterRequestKey() };
  return ref.current.key;
}

function session(scope: string) {
  if (!scope || getAuthScope() !== scope) throw new Error('water_session_changed');
  return scope;
}

export async function readFieldSources(field: string, scope: string, signal?: AbortSignal): Promise<FieldSources> {
  const { data } = await kongApi.get<FieldSources>(
    `/api/v1/fields/${encodeURIComponent(field)}/water-ledger`,
    { params: { view: 'sources' }, expectedAuthScope: session(scope), signal },
  );
  session(scope);
  if (data?.field_id !== field || !data.farm_id || !data.revision ||
      !Array.isArray(data.sources) || !Array.isArray(data.assignments)) throw new Error('invalid_source_view');
  return data;
}

export async function writeFieldSources(field: string, scope: string, command: SourceCommand, key: string) {
  const { data } = await kongApi.post(
    `/api/v1/fields/${encodeURIComponent(field)}/water-ledger`, command,
    { expectedAuthScope: session(scope), headers: { 'Idempotency-Key': key } },
  );
  session(scope);
  if (data?.field_id !== field || !data.revision ||
      (command.source_action === 'register' ? !data.source_id || data.status !== 'registered'
        : data.status !== 'assigned' || !Array.isArray(data.source_ids))) throw new Error('invalid_source_receipt');
  return data;
}

export type SourceSample =
  | { approves_sample_id: string }
  | { sampled_at: string; quality: string; ec_ds_m: string; laboratory?: string; report_ref?: string;
      ph?: string; sar?: string; sodium_meq_l?: string; magnesium_meq_l?: string; calcium_meq_l?: string };

export async function writeSourceSample(
  view: FieldSources, sourceId: string, scope: string, payload: SourceSample, key: string,
) {
  const { data } = await kongApi.post(
    `/api/v1/irrigation/water-sources/${encodeURIComponent(sourceId)}/quality-samples`, payload,
    { params: { field_id: view.field_id, assignment_revision: view.revision },
      expectedAuthScope: session(scope), headers: { 'Idempotency-Key': key } },
  );
  session(scope);
  if (!data?.sample_id || data.water_source_id !== sourceId ||
      typeof data.pending_second_approval !== 'boolean' || typeof data.decision_grade !== 'boolean' ||
      ('approves_sample_id' in payload && data.approves_sample_id !== payload.approves_sample_id)) {
    throw new Error('invalid_quality_receipt');
  }
  return data;
}
