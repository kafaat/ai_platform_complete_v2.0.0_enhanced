import { describe, expect, it } from 'vitest';
import { resolveTerrainDevices, validatedInstallation } from './terrainDevices';

const point = { lat: 15.3, lon: 44.2, height_m: 2 };
const valve = {
  field_id: 'f1', device_id: 'd1', name: 'Valve', type: 'actuator',
  online: false, last_seen_at: '2026-01-02T03:04:05Z', installation: point,
};

describe('WebGIS device identity', () => {
  it('retains individual IDs, contact time and installation even for offline devices', () => {
    const other = { ...valve, device_id: 'd2', installation: null, online: true };
    const result = resolveTerrainDevices([valve, other, { ...valve, device_id: 'd3', field_id: 'f2' }], 'f1');
    expect(result.map(r => r.device_id)).toEqual(['d1', 'd2']);
    expect(result[0]).toMatchObject({ online: false, last_seen_at: valve.last_seen_at, installation: point });
    expect(result[1].installation).toBeNull();
  });
  it('rejects duplicate IDs even across fields', () => {
    expect(resolveTerrainDevices([valve, { ...valve, field_id: 'f2' }], 'f1')).toEqual([]);
  });
  it('never promotes representative field coordinates to a device installation', () => {
    const row = { ...valve, installation: undefined, lat: 15, lon: 44, height_m: 1 };
    expect(resolveTerrainDevices([row], 'f1')[0].installation).toBeNull();
  });
  it('does not trust absent devices, blank IDs or a previous field', () => {
    expect(resolveTerrainDevices(undefined, 'f1')).toEqual([]);
    expect(resolveTerrainDevices([valve], undefined)).toEqual([]);
    expect(resolveTerrainDevices([valve], 'f2')).toEqual([]);
    expect(resolveTerrainDevices([{ ...valve, device_id: ' ' }], 'f1')).toEqual([]);
    expect(resolveTerrainDevices([{ ...valve, field_id: null }], null)).toEqual([]);
  });
  it.each([null, {}, false, { lat: 91 }, { lon: -181 }, { lat: '15' },
    { lon: NaN }, { height_m: 0 }, { height_m: Infinity }, { height_m: true },
  ].map(value => ({ value })))('rejects invalid survey $value', ({ value }) => {
    const input = value && typeof value === 'object' && Object.keys(value).length ? { ...point, ...value } : value;
    expect(validatedInstallation(input)).toBeNull();
  });
  it('preserves zero coordinates and emits only the whitelist', () => {
    expect(validatedInstallation({ lat: 0, lon: 0, height_m: 0.1, private_notes: 'x' }))
      .toEqual({ lat: 0, lon: 0, height_m: 0.1 });
  });
});
