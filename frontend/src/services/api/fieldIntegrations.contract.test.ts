import { expect, it, vi } from 'vitest';
import { isCanonicalFieldGeometry } from '../../lib/canonicalGeometry';
import { getFieldIntegrations } from './fieldOperating';

const get = vi.hoisted(() => vi.fn());
vi.mock('./client', () => ({ kongApi: { get } }));

it('pins the identity and rejects a different field, device or untyped switch', async () => {
  const data = {
    tenant_id: 'tenant', farm_id: 'farm', field_id: 'field 1', season_id: null, device_id: 'd',
    links: { stress: false, leases: true, manual: false, salinity: false, observations: true, economics: true },
    memory: null,
  };
  const opts = { signal: new AbortController().signal, expectedAuthScope: 'identity', tenant: 'tenant' };
  const read = () => getFieldIntegrations('field 1', null, 'd', opts);
  get.mockResolvedValueOnce({ data });
  await expect(read()).resolves.toEqual(data);
  expect(get).toHaveBeenCalledWith('/api/v1/fields/field%201', expect.objectContaining({
    expectedAuthScope: 'identity', signal: opts.signal,
  }));
  for (const delta of [{ field_id: 'other' }, { device_id: null }, { links: { ...data.links, leases: 'true' } }]) {
    get.mockResolvedValueOnce({ data: { ...data, ...delta } });
    await expect(read()).rejects.toThrow('unexpected integration scope');
  }
});

it('recognises the platform bbox in longitude/latitude with area in hectares', () => {
  const field = {
    geometry: { type: 'Polygon', coordinates: [[[44, 15], [44.001, 15], [44, 15.001], [44, 15]]] },
    bbox: { min_lng: 44, min_lat: 15, max_lng: 44.001, max_lat: 15.001 },
    area_ha: 0.6, revision: null, source: 'gis-guard-v2-multipolygon',
  };
  expect(isCanonicalFieldGeometry(field)).toBe(true);
  expect(isCanonicalFieldGeometry({ ...field, area_ha: null })).toBe(false);
});
