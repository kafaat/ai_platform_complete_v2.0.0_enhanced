import { kongApi } from './client';
import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';

export interface CurrentCertificate {
  tenant_id: string; field_id: string; system_id: string; certificate_id: string;
  certificate_digest: string; commissioning_version: number; status: 'pass' | 'degraded';
  valid_until: string; permitted_execution_modes: string[]; warnings: string[];
}
export interface Scenario {
  requested_mode: 'automated' | 'supervised';
  decision_approved: boolean; telemetry_fresh: boolean; blocking_alarm: boolean;
  execution_window_valid: boolean; adapter_capable: boolean;
}
interface Eligibility {
  result_kind: 'eligibility_preview'; persisted: false; dispatch_authorized: false;
  execution_allowed: boolean; blocking_reasons: string[]; requested_mode: string;
  certificate_digest: string | null;
}

export async function getCurrentCertificate(context: InspectionScope, systemId: string, fieldId: string) {
  assertInspectionSession(context);
  const { data } = await kongApi.get<CurrentCertificate>(
    `/api/v1/irrigation/engineering/commissioning/systems/${encodeURIComponent(systemId)}/current`,
    { expectedAuthScope: context.authScope },
  );
  assertInspectionSession(context);
  if (!data?.certificate_id || data.system_id !== systemId || data.field_id !== fieldId ||
      data.tenant_id !== context.scope || !data.certificate_digest || !['pass', 'degraded'].includes(data.status) ||
      !(Date.parse(data.valid_until) > Date.now()) || !Array.isArray(data.permitted_execution_modes) ||
      !Array.isArray(data.warnings)) throw new Error('certificate_unconfirmed');
  return data;
}

export async function previewEligibility(context: InspectionScope, certificate: CurrentCertificate, scenario: Scenario) {
  assertInspectionSession(context);
  const { data } = await kongApi.post<Eligibility>(
    '/api/v1/irrigation/engineering/commissioning/authorize', { ...scenario, certificate },
    { expectedAuthScope: context.authScope },
  );
  assertInspectionSession(context);
  if (data?.result_kind !== 'eligibility_preview' || data.persisted !== false || data.dispatch_authorized !== false ||
      data.requested_mode !== scenario.requested_mode || !Array.isArray(data.blocking_reasons) ||
      typeof data.execution_allowed !== 'boolean' || data.certificate_digest !== certificate.certificate_digest ||
      (data.execution_allowed && data.blocking_reasons.length) || !(Date.parse(certificate.valid_until) > Date.now())) {
    throw new Error('eligibility_unconfirmed');
  }
  return data;
}

// This branch of the commissioning writer stores an asset design only.
export async function saveAssetDesign(context: InspectionScope, design: {
  record: 'asset_design'; asset_id: string; field_id: string; quantities: Record<string, unknown>;
  source_reference: string; observed_at: string;
}) {
  assertInspectionSession(context);
  const { data } = await kongApi.post<{ newer_design_exists: boolean }>(
    '/api/v1/irrigation/engineering/commissioning/certificates', design,
    { expectedAuthScope: context.authScope },
  );
  assertInspectionSession(context);
  return data;
}

export type ProjectAssets = Record<
  'project_id' | 'machine_id' | 'pump_id' | 'controller_id' | 'package_id' | 'energy_system_id', string
>;

export async function publishProjectGraph(
  context: InspectionScope, field: string, assets: ProjectAssets, key: string,
) {
  assertInspectionSession(context);
  const { project_id, ...components } = assets;
  const { data } = await kongApi.post(
    `/api/v1/irrigation/engineering/projects/${encodeURIComponent(project_id)}/capability-graph`,
    components, {
      params: { field_id: field }, expectedAuthScope: context.authScope,
      headers: { 'Idempotency-Key': key },
    },
  );
  assertInspectionSession(context);
  if (data?.tenant_id !== context.scope || data.field_id !== field ||
      data.project_id !== project_id || data.machine_id !== components.machine_id ||
      !/^[a-f0-9]{64}$/.test(data.capability_digest) ||
      !['verified', 'degraded', 'blocked'].includes(data.status)) throw new Error('unconfirmed graph');
  return { status: String(data.status), digest: String(data.capability_digest) };
}
