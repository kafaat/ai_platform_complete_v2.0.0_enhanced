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

export async function readFieldSources(field: string, scope: string): Promise<FieldSources> {
  const { data } = await kongApi.get<FieldSources>(
    `/api/v1/fields/${encodeURIComponent(field)}/water-ledger`,
    { params: { view: 'sources' }, expectedAuthScope: session(scope) },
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
