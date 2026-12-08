import { describe, expect, it } from 'vitest';
import { seasonWaterPeriod, seasonIrrigationMm } from './seasonWaterEvidence';

const active = { field_id: 'pivot-a', season_id: 'wheat-2026', status: 'active', sowing_date: '2026-11-01', season_end: '2027-03-01' };
const past = { ...active, season_id: 'wheat-2025', status: 'closed', sowing_date: '2025-11-01', season_end: '2026-03-01' };
const today = '2026-12-06';
const period = { from: '2026-11-01', to: '2026-12-05' };

describe('season water evidence', () => {
  it('uses the active season window, excluding the previous season and incomplete UTC day', () => {
    expect(seasonWaterPeriod('pivot-a', active, [active, past], today)).toEqual(period);
  });
  it('uses the closed season end, not the current day', () => {
    expect(seasonWaterPeriod('pivot-a', past, [active, past], today)).toEqual({ from: '2025-11-01', to: '2026-03-01' });
  });
  it('refuses another field and an absent or duplicate season', () => {
    expect(seasonWaterPeriod('pivot-b', active, [active], today)).toBeNull();
    expect(seasonWaterPeriod('pivot-a', active, [], today)).toBeNull();
    expect(seasonWaterPeriod('pivot-a', active, [active, active], today)).toBeNull();
  });
  it('refuses planned, invalid, future or incomplete closed seasons', () => {
    for (const s of [
      { ...active, status: 'planned' },
      { ...active, sowing_date: '2026-11-31' },
      { ...active, sowing_date: today },
      { ...past, season_end: null },
      { ...past, season_end: '2027-01-01' },
    ]) expect(seasonWaterPeriod('pivot-a', s, [s], today)).toBeNull();
  });
  it('withholds ambiguous overlapping or unbounded historical seasons', () => {
    expect(seasonWaterPeriod('pivot-a', active, [active, { ...past, season_end: '2026-11-02' }], today)).toBeNull();
    expect(seasonWaterPeriod('pivot-a', active, [active, { ...past, season_end: null }], today)).toBeNull();
  });
  it('accepts zero only from the exact field and date-bounded response', () => {
    expect(seasonIrrigationMm('pivot-a', period, { field_id: 'pivot-a', period, efficiency: { irrigation_mm_total: 0 } })).toBe(0);
    expect(seasonIrrigationMm('pivot-a', period, { field_id: 'pivot-a', period, efficiency: { irrigation_mm_total: 120 } })).toBe(120);
  });
  it('withholds stale or missing period evidence rather than reusing a lifetime total', () => {
    for (const evidence of [
      { field_id: 'pivot-b', period, efficiency: { irrigation_mm_total: 120 } },
      { field_id: 'pivot-a', efficiency: { irrigation_mm_total: 120 } },
      { field_id: 'pivot-a', period: { ...period, from: '2025-11-01' }, efficiency: { irrigation_mm_total: 120 } },
      { field_id: 'pivot-a', period, efficiency: { irrigation_mm_total: null } },
      { field_id: 'pivot-a', period, efficiency: { irrigation_mm_total: -1 } },
    ]) expect(seasonIrrigationMm('pivot-a', period, evidence)).toBeNull();
  });
});
