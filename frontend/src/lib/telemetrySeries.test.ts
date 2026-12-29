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

  it('tells a second value of one instant from the first', () => {
    const second = { ...point, value: 44, measurement_key: 'dup_1', measurement_conflict: true };
    expect(telemetrySeries([point, second])).toEqual([[point], [second]]);
    expect(telemetryLabel(second)).toContain('قيمة ثانية مختلفة');
    expect(telemetryLabel(point)).not.toContain('قيمة ثانية');
    expect(telemetrySeriesKey({ ...point, measurement_conflict: false })).toBe(telemetrySeriesKey(point));
  });

  it('never takes a reading that was corrected since for the current one', () => {
    const wrong = { ...point, value: 80, measurement_superseded: true };
    const before = { ...point, value: 27, measurement_key: 'zero', recorded_at: '2026-12-19T10:00:00Z', measurement_superseded: false };
    expect(telemetrySeries([wrong, before])).toEqual([[before], [wrong]]);
    expect(telemetryLabel(wrong)).toContain('صُحّحت لاحقًا');
    expect(telemetryLabel(before)).not.toContain('صُحّحت');
    // null: the server cannot tell. Such a reading stays with the others.
    expect(telemetrySeriesKey({ ...point, measurement_superseded: null })).toBe(telemetrySeriesKey(point));
  });

  it('orders by measurement time and ignores replayed identities', () => {
    const old = { ...point, measurement_key: 'two', recorded_at: '2026-12-19T10:00:00Z',
      received_at: '2026-12-21T11:00:00Z' };
    expect(telemetrySeries([old, point, old])).toEqual([[point, old]]);
  });
});
