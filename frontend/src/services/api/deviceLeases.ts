import { kongApi } from './client';

type Binding = { field_id: string; device_id: string };
type Request = Binding & (
  { action: 'availability' } |
  { action: 'grant'; consent: true; voice_consent: true } |
  { action: 'revoke'; session_id: string }
);
export type Lease = { session_id: string; expires_at: number };

export async function provisionDevice(body: Request, expectedAuthScope: string, signal?: AbortSignal) {
  const { data } = await kongApi.post('/api/v1/realtime/device-provisioning', body, { signal, expectedAuthScope });
  if (body.action === 'availability' && data?.available === true) return true;
  if (body.action === 'revoke' && ['closed', 'not_found'].includes(data?.status)) return data.status as 'closed' | 'not_found';
  if (body.action !== 'revoke' && data?.status === 'active' && /^[0-9a-f]{32}$/.test(data.session_id) &&
      Number.isFinite(data.expires_at) && data.expires_at * 1000 > Date.now()) {
    return { session_id: String(data.session_id), expires_at: Number(data.expires_at) };
  }
  throw new Error('invalid device response');
}
