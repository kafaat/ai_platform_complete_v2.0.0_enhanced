import { describe, expect, it } from 'vitest';
import { telemetryLabel, telemetrySeries, telemetrySeriesKey } from './telemetrySeries';

const point = {
  device_id: 'p', sensor_type: 'soil_moisture', value: 21, unit: '%',
  recorded_at: '2026-12-20T10:00:00Z', recorded_at_declared: true,
  depth_from_cm: 0, depth_to_cm: 20, channel_id: '1', calibration_id: 'c',
  measurement_key: 'one',
};

describe('device telemetry series', () => {
  it('keeps simultaneous channels and intervals distinct on both screens', () => {
    const readings = [
      point, { ...point, depth_from_cm: 20, depth_to_cm: 40 },
      { ...point, device_id: 'p2' }, { ...point, sensor_type: 'soil_temperature' },
      { ...point, channel_id: '2' }, { ...point, unit: 'm3/m3' },
      { ...point, calibration_id: 'c2' }, { ...point, recorded_at_declared: false },
    ];
    expect(new Set(readings.map(telemetrySeriesKey)).size).toBe(readings.length);
    expect(telemetrySeries(readings)).toHaveLength(readings.length);
    expect(telemetryLabel(point)).toContain('0–20 سم');
    expect(telemetryLabel(readings[1])).toContain('20–40 سم');
  });

  it('orders by measurement time and ignores replayed identities', () => {
    const old = { ...point, measurement_key: 'two', recorded_at: '2026-12-19T10:00:00Z',
      received_at: '2026-12-21T11:00:00Z' };
    expect(telemetrySeries([old, point, old])).toEqual([[point, old]]);
  });
});
