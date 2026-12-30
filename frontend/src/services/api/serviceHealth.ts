import { kongApi } from './client';

const CARDS = [
  'auth-service', 'indicators-service', 'vegetation-service', 'weather-service',
  'soil-service', 'supervisor-agent', 'notification-agent',
] as const;

export interface ServiceHealth {
  name: string;
  status: 'ok' | 'error' | 'unknown' | 'forbidden';
  latency: number | null;
}

function unreadable(status: 'unknown' | 'forbidden'): ServiceHealth[] {
  return CARDS.map(name => ({ name, status, latency: null }));
}

export function serviceCards(body: unknown): ServiceHealth[] {
  const snapshot = body as { component?: unknown; services?: unknown } | null;
  if (snapshot?.component !== 'service-health' || !Array.isArray(snapshot.services)) {
    return unreadable('unknown');
  }
  const services = snapshot.services;
  return CARDS.map(name => {
    const rows = services.filter(row => row?.name === name);
    const row = rows.length === 1 ? rows[0] : null;
    const status = row?.status;
    return {
      name,
      status: status === 'ok' || status === 'error' || status === 'forbidden' ? status : 'unknown',
      latency: Number.isSafeInteger(row?.latency) && row.latency >= 0 ? row.latency : null,
    };
  });
}

export async function fetchServiceHealth(): Promise<ServiceHealth[]> {
  try {
    const { data } = await kongApi.get('/api/v1/settings', { params: { view: 'service-health' }, timeout: 5000 });
    return serviceCards(data);
  } catch (err) {
    // A refusal or failure of the aggregate never proves seven individual outages.
    const code = (err as { response?: { status?: number } } | null)?.response?.status;
    return unreadable(code === 401 || code === 403 ? 'forbidden' : 'unknown');
  }
}
