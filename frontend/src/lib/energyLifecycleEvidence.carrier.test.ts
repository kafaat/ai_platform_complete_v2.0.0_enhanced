// Carrier #1788 (lab receipt 1788-v2): cases the reader refuses whose refusal no other test proves.
// T01/T03: the label and ROI checks in readLifecycleEnergyComparison were only exercised through
// fixtures that scopeComparisonMatchesPeriods rejected first. T10: a blank season matched by a
// blank stored season_id must still be refused by the trim check itself.
import { describe, expect, it } from 'vitest';
import { attachStoredMpc, readLifecycleEnergyComparison, readStoredMpcStatus, scopeComparisonMatchesPeriods } from './energyLifecycleEvidence';

const mpc = 'irrigation_capability_specific_energy' as const;
const booster = 'booster_pump_only' as const;

describe('owner energy-scope label and ROI', () => {
  it('withholds ROI on a mixed-scope claim even where the periods really are mixed', () => {
    // The periods support the claim, so only the ROI rule can refuse it.
    expect(scopeComparisonMatchesPeriods('different_or_mixed_scope', [mpc, booster], [mpc])).toBe(true);
    expect(readLifecycleEnergyComparison('different_or_mixed_scope', 12.5)).toBeNull();
    expect(readLifecycleEnergyComparison('different_or_mixed_scope', 0)).toBeNull();
    expect(readLifecycleEnergyComparison('different_or_mixed_scope', null))
      .toEqual({ energyScopeComparison: 'different_or_mixed_scope', incremental_roi_pct: null });
  });
  it.each(['same_scope', 'SAME_DECLARED_SCOPE', '', null, 7])('refuses the unknown label %j over consistent periods', label => {
    // Single, equal declared scopes: the consistency check would accept a same-scope claim.
    expect(scopeComparisonMatchesPeriods('same_declared_scope', [mpc], [mpc])).toBe(true);
    expect(readLifecycleEnergyComparison(label, 4)).toBeNull();
    expect(readLifecycleEnergyComparison(label, null)).toBeNull();
  });
  it('keeps the known labels that carry ROI', () => {
    expect(readLifecycleEnergyComparison('same_declared_scope', 4)).toEqual({ energyScopeComparison: 'same_declared_scope', incremental_roi_pct: 4 });
    expect(readLifecycleEnergyComparison('manual_scope_unverified', 4)).toEqual({ energyScopeComparison: 'manual_scope_unverified', incremental_roi_pct: 4 });
  });
});

describe('stored MPC link with a blank season', () => {
  const manual = () => ({ currency: 'YER', horizon_years: 10, discount_rate: 0.05, baseline: 'grid',
    options: ['grid', 'diesel', 'solar'].map(source => ({ source, annual_delivered_m3: 50000, annual_energy_kwh: 10000, derived_from: null })) });
  const schedule = (season_id: string) => ({ tenant_id: 'tenant-a', field_id: 'pivot-a', season_id,
    facts_source: 'server_owned_canonical_truth', persistence_status: 'persisted', recommendation_only: true,
    execution_allowed: false, status: 'verified', schedule_digest: 'a'.repeat(64), horizon_hours: 24 });
  it('links when the workspace season matches the stored one', () => {
    expect(attachStoredMpc(manual(), schedule('wheat'), 'pivot-a', 'tenant-a', 'wheat')).not.toBeNull();
  });
  it.each(['', ' ', '\t', '   '])('refuses a blank season %j even when the stored season_id is the same blank', season => {
    expect(attachStoredMpc(manual(), schedule(season), 'pivot-a', 'tenant-a', season)).toBeNull();
  });
});

describe('stored recommendation status', () => {
  const stored = {
    tenant_id: 'tenant-a', field_id: 'pivot-a', season_id: 'wheat',
    facts_source: 'server_owned_canonical_truth', persistence_status: 'persisted',
    recommendation_only: true, execution_allowed: false, schedule_digest: 'd'.repeat(64),
    horizon_hours: 24, status: 'blocked' as unknown,
  };
  const read = (change: object = {}, field = 'pivot-a', tenant = 'tenant-a', season: string | null = 'wheat') =>
    readStoredMpcStatus({ ...stored, ...change }, field, tenant, season);

  it.each(['verified', 'degraded', 'blocked'])('reads %s of the field\'s own stored plan', status => {
    expect(read({ status })).toBe(status);
  });
  it.each([
    { tenant_id: 'tenant-b' }, { field_id: 'pivot-b' }, { season_id: 'old' }, { facts_source: 'browser' },
    { persistence_status: 'not_persisted' }, { recommendation_only: false }, { recommendation_only: undefined },
    { execution_allowed: true }, { execution_allowed: undefined }, { schedule_digest: 'short' },
    { schedule_digest: undefined }, { horizon_hours: 12 }, { horizon_hours: '24' },
    { status: 'other' }, { status: undefined }, { status: true },
  ])('has no status for a plan with %j', change => {
    expect(read(change)).toBeNull();
  });
  it('does not match a blank identity with a blank one', () => {
    expect(read({ tenant_id: ' ' }, 'pivot-a', ' ')).toBeNull();
    expect(read({ field_id: ' ' }, ' ')).toBeNull();
    expect(read({ season_id: ' ' }, 'pivot-a', 'tenant-a', ' ')).toBeNull();
    expect(read({ season_id: null }, 'pivot-a', 'tenant-a', null)).toBeNull();
  });
});
