import { kongApi } from './client';

export const calibrationWindow = 500;

export type CalibrationSummary =
  | { state: 'available'; count: number; scopedOnly: boolean }
  | { state: 'denied' | 'unavailable' | 'unverified' };

const summaryFields = new Set([
  'tenant_id', 'model_id', 'feature_set_id', 'authoritative', 'persisted',
  'read_only', 'summary_only', 'scoped_only', 'count',
]);

// Request the farm-filtered projection. Never pass an upstream body, a row,
// a fingerprint or an Axios error into the workbench's state.
export async function readCalibrationSummary(
  model: string, features: string | null, tenant: string, authScope: string, signal: AbortSignal,
): Promise<CalibrationSummary> {
  try {
    const { status, data } = await kongApi.get('/api/v1/learning/calibration-dataset', {
      expectedAuthScope: authScope, signal,
      params: {
        model_id: model, ...(features ? { feature_set_id: features } : {}),
        limit: calibrationWindow, summary_only: true,
      },
      validateStatus: code => [200, 401, 403, 503].includes(code),
    });
    if (status === 401 || status === 403) return { state: 'denied' };
    if (status !== 200) return { state: 'unavailable' };
    if (data?.summary_only !== true || data.authoritative !== true || data.persisted !== true ||
        data.read_only !== true || data.model_id !== model || data.feature_set_id !== features ||
        data.tenant_id !== tenant || typeof data.scoped_only !== 'boolean' ||
        !Number.isSafeInteger(data.count) || data.count < 0 || data.count > calibrationWindow ||
        Object.keys(data).some(key => !summaryFields.has(key))) return { state: 'unverified' };
    return { state: 'available', count: data.count, scopedOnly: data.scoped_only };
  } catch {
    return { state: 'unavailable' };
  }
}
