import { getAuthScope } from '../../lib/authStorage';
import { kongApi } from './client';

type Evidence = { evidence_ref: string; evidence_sha256: string };
export type CalibrationChange =
  | ({ action: 'activate'; valid_until: string } & ({ review_id: string } | (Evidence & { raw_fraction: number })))
  | ({ action: 'revoke' } & Evidence);

export interface CalibrationScope {
  tenant: string;
  actor: string;
  field: string;
  season: string;
  sowing: string;
  cultivar: string | null;
}

export interface CalibrationPreview {
  action: CalibrationChange['action'];
  digest: string;
  crop: string;
  farm: string | null;
  region: string;
  irrigation: string | null;
  stage: string;
  previous: number | null;
  previousUntil: string | null;
  fraction: number | null;
  until: string | null;
  unchanged: boolean;
  effect: string;
  blocked: boolean;
}

export type CalibrationResult =
  | { state: 'preview'; target: CalibrationPreview }
  | { state: 'confirmed' | 'denied' | 'invalid' | 'changed' | 'unverified' | 'inactive' };

const text = (s: unknown) => typeof s === 'string' && !!s.trim();
const ratio = (n: unknown) => typeof n === 'number' && n >= 0.30 && n <= 0.70;
const digest = (s: unknown) => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s);
const effects = new Map<string | null, [boolean | null, string]>([
  [null, [true, 'تُستخدم العتبة في حساب التوصيات التالية.']],
  ['next_ledger_run', [true, 'تُستخدم العتبة عند حساب الرصيد المائي التالي.']],
  ['no_water_ledger', [null, 'لا يوجد رصيد مائي بعد. يتوقف أثر المعايرة على حسابه لاحقاً.']],
  ['ledger_depletion_unavailable', [null, 'ينقص قياس الاستنزاف. أثر المعايرة غير مؤكّد حتى يتوفّر.']],
  ['field_location_missing', [false, 'تنقص إحداثيات الحقل.']],
  ['field_elevation_missing', [false, 'ينقص ارتفاع الحقل.']],
  ['field_crop_differs', [false, 'يختلف محصول الموسم عن محصول الحقل.']],
  ['rainfed_field', [false, 'الحقل بعليّ.']],
  ['revoked', [false, 'ستُلغى معايرة هذه المرحلة.']],
]);

export async function requestIrrigationCalibration(
  scope: CalibrationScope, change: CalibrationChange, signal: AbortSignal, reviewed?: CalibrationPreview,
): Promise<CalibrationResult> {
  const auth = JSON.stringify([scope.tenant, scope.actor]);
  const matches = () => !signal.aborted && getAuthScope() === auth;
  if (!matches()) return {state: 'denied'};
  if (!text(scope.field) || !text(scope.season) ||
      (reviewed && (!digest(reviewed.digest) || reviewed.action !== change.action || reviewed.blocked || reviewed.unchanged)) ||
      (change.action === 'activate' && !(Date.parse(change.valid_until) > Date.now()))) return {state: 'invalid'};
  try {
    // The outer action is never a legacy write. An older server will reject the envelope.
    const { status, data } = await kongApi.post(
      `/api/v1/calibration/fields/${encodeURIComponent(scope.field)}/irrigation-raw`,
      { action: reviewed ? 'confirm' : 'preview', expected_season_id: scope.season, change,
        ...(reviewed ? {expected_scope_digest: reviewed.digest} : {}) },
      { signal, expectedAuthScope: auth, validateStatus: s => [200, 401, 403, 404, 409, 422].includes(s) },
    );
    if (!matches() || status === 401 || status === 403) return {state: 'denied'};
    if (status === 409 && data?.detail === 'irrigation_calibration_not_active') return {state: 'inactive'};
    if (status === 409 || status === 404) return {state: 'changed'};
    if (status === 422) return {state: 'invalid'};
    const effect = effects.get(data?.effect?.reason);
    if (status !== 200 || !effect || data.effect.takes_effect !== effect[0] ||
        (data.effect.reason === 'revoked') !== (change.action === 'revoke') ||
        data.tenant_id !== scope.tenant || data.actor_id !== scope.actor ||
        data.field_id !== scope.field || data.season_id !== scope.season ||
        data.sowing_date !== scope.sowing || data.cultivar !== scope.cultivar ||
        data.action !== change.action || !digest(data.scope_digest) ||
        !text(data.crop) || !text(data.region) || !text(data.stage) ||
        (data.farm_id !== null && !text(data.farm_id)) ||
        (data.irrigation_type !== null && !text(data.irrigation_type)) ||
        typeof data.unchanged !== 'boolean' ||
        !(data.current_fraction === null && data.current_until === null ||
          ratio(data.current_fraction) && text(data.current_until) && Date.parse(data.current_until) > Date.now()) ||
        (change.action === 'activate'
          ? !ratio(data.raw_fraction) || ('raw_fraction' in change && data.raw_fraction !== change.raw_fraction) ||
            !text(data.valid_until) || Date.parse(data.valid_until) !== Date.parse(change.valid_until)
          : data.raw_fraction !== null || data.valid_until !== null || data.current_fraction === null)) {
      return {state: 'unverified'};
    }
    const target: CalibrationPreview = {
      action: change.action, digest: data.scope_digest, crop: data.crop, farm: data.farm_id,
      region: data.region, irrigation: data.irrigation_type, stage: data.stage, previous: data.current_fraction,
      previousUntil: data.current_until, fraction: data.raw_fraction, until: data.valid_until,
      unchanged: data.unchanged, effect: effect[1], blocked: change.action === 'activate' && effect[0] === false,
    };
    if (reviewed) {
      return data.mode === 'confirmed' && text(data.version) && JSON.stringify(target) === JSON.stringify(reviewed)
        ? {state: 'confirmed'} : {state: 'unverified'};
    }
    return data.mode === 'preview' && data.version === undefined ? {state: 'preview', target} : {state: 'unverified'};
  } catch {
    return {state: 'unverified'};
  }
}
