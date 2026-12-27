import { describe, expect, it } from 'vitest';
import { changesBetweenApproved, inSatelliteSeries, isApproved, withoutRefusedZones } from './imageApproval';

describe('an image raster-service refuses to approve', () => {
  it('is refused by an explicit flag only', () => {
    expect(isApproved({ quality_gate_passed: false })).toBe(false);
    for (const image of [{ quality_gate_passed: true }, {}, null, undefined]) {
      expect(isApproved(image)).toBe(true);
    }
  });

  it('gives no change of its own and none to the date after it', () => {
    const changes = changesBetweenApproved([
      { date: '2026-01-01', value: 0.5 },
      { date: '2026-01-06', value: 0.21, diagnosticOnly: true },
      { date: '2026-01-11', value: 0.62 },
      { date: '2026-01-16', value: null },
      { date: '2026-01-21', value: 0.6 },
    ]);
    expect([...changes.keys()]).toEqual(['2026-01-11']);
    expect(changes.get('2026-01-11')).toBeCloseTo(0.12);
  });

  it('is not put in one series with the satellite when a drone took it', () => {
    expect(inSatelliteSeries({ quality_gate_passed: true, drone_image: true })).toBe(false);
    expect(inSatelliteSeries({ quality_gate_passed: false })).toBe(false);
    expect(inSatelliteSeries({ quality_gate_passed: true })).toBe(true);
    const changes = changesBetweenApproved([
      { date: '2026-01-01', value: 0.5 },
      { date: '2026-01-06', value: 0.8, drone: true },
      { date: '2026-01-11', value: 0.62 },
    ]);
    expect([...changes.keys()]).toEqual(['2026-01-11']);
    expect(changes.get('2026-01-11')).toBeCloseTo(0.12);
  });

  it('keeps its picture and figures, not its zones', () => {
    const grid = { zones: [1], stats: { mean: 0.2 }, indicator_product: { quality_gate_passed: true } };
    expect(withoutRefusedZones(grid)).toBe(grid);
    const refused = { ...grid, indicator_product: { quality_gate_passed: false } };
    expect(withoutRefusedZones(refused)).toEqual({ ...refused, zones: [] });
  });
});
