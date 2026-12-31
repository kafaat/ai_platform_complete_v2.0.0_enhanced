import { kongApi } from './client';

export interface ControllerProfile {
  profile_id: string;
  vendor: string;
  controller_model: string;
  task_controller_version: string;
  supported_units: string[];
  revision: string;
}
interface Context {
  fieldId: string;
  prescriptionId: string;
  expectedAuthScope: string;
  signal: AbortSignal;
}
function pathFor(ctx: Context) {
  return `/api/v1/fields/${encodeURIComponent(ctx.fieldId)}/prescriptions/${encodeURIComponent(ctx.prescriptionId)}`;
}
function validProfile(p: ControllerProfile) {
  return p && [p.profile_id, p.vendor, p.controller_model, p.task_controller_version, p.revision]
    .every(s => typeof s === 'string' && s.trim()) &&
    Array.isArray(p.supported_units) && p.supported_units.every(unit => typeof unit === 'string' && unit.trim());
}
export async function controllerChoices(ctx: Context): Promise<ControllerProfile[]> {
  const {data} = await kongApi.get(pathFor(ctx) + '/export', {
    params: {format: 'isoxml', profiles_only: true},
    signal: ctx.signal, expectedAuthScope: ctx.expectedAuthScope,
  });
  if (data?.field_id !== ctx.fieldId || data?.prescription_id !== ctx.prescriptionId ||
      !Array.isArray(data.profiles) || !data.profiles.every(validProfile) ||
      new Set(data.profiles.map((p: ControllerProfile) => p.profile_id)).size !== data.profiles.length) {
    throw new Error('Invalid prescription profile list');
  }
  return data.profiles;
}

export async function getControllerPackage(ctx: Context, choice: ControllerProfile | {artifactId: string}) {
  const replay = 'artifactId' in choice;
  if (replay ? !choice.artifactId?.trim() : !validProfile(choice)) throw new Error('Missing controller reference');
  const {data, headers} = await kongApi.get<Blob>(pathFor(ctx) + '/export', {
    params: { format: 'isoxml', ...(replay ? {artifact_id: choice.artifactId} : {
      machine_profile_id: choice.profile_id, profile_revision: choice.revision,
    }) },
    signal: ctx.signal, expectedAuthScope: ctx.expectedAuthScope, responseType: 'blob',
  });
  const artifactId = replay ? choice.artifactId : headers['x-artifact-id'];
  const checksum = headers['x-package-sha256'];
  if (typeof artifactId !== 'string' || !/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(artifactId)
      || typeof checksum !== 'string' || !/^[0-9a-f]{64}$/i.test(checksum)
      || data?.type !== 'application/zip' || data.size < 4) throw new Error('Invalid ISOXML receipt');
  const bytes = await data.arrayBuffer();
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  const actual = Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2,'0')).join('');
  if (actual !== checksum.toLowerCase() || new DataView(bytes).getUint32(0) !== 0x504b0304) {
    throw new Error('Invalid ISOXML archive');
  }
  return {artifactId, checksum: actual, blob: data};
}
