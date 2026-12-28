import { describe, expect, it } from 'vitest';
import { readAquiferPlanEvidence } from './aquiferPlanEvidence';

const a = 'a'.repeat(64), b = 'b'.repeat(64), c = 'c'.repeat(64);
const start = '2026-12-14T00:00:00+00:00', mid = '2026-12-14T12:00:00+00:00', end = '2026-12-15T00:00:00+00:00';
function fixture() {
  const p = { schema_version: 'aquifer_allocation_view.v1', field_id: 'pivot-a', budget_kind: 'approved', operational_authority: true,
    budget_id: 'synthetic-lab-1', budget_version: 'v1', authority_ref: 'lab-fixture-only', shared_resource_id: 'aquifer-a',
    budget_digest: b, digest: c, remaining_m3: '540.000000', window_start: start, window_end: mid };
  return { field_id: 'pivot-a', source_digests: { aquifer_allocation_digest: a }, aquifer_allocation: { schema_version: 'aquifer_plan_budget.v1', field_id: 'pivot-a', binding_rule: 'smallest_period_remaining',
    operational_authority: true, digest: a, remaining_m3: '0E-6', window_start: start, window_end: end,
    periods: [p, { ...p, budget_id: 'synthetic-lab-2', remaining_m3: '0E-6', window_start: mid, window_end: end }] } };
}
type Fixture = ReturnType<typeof fixture>;
describe('owner aquifer budget evidence in energy planning', () => {
  it('distinguishes missing evidence from zero', () => expect(readAquiferPlanEvidence({}, 'pivot-a')).toEqual({ kind: 'not_reported' }));
  it('preserves both period pins and exact Decimal text', () => {
    const result = readAquiferPlanEvidence(fixture(), 'pivot-a');
    expect(result).toMatchObject({ kind: 'available', remaining: '0E-6', digest: a,
      periods: [{ remaining: '540.000000', budgetDigest: b }, { remaining: '0E-6', budgetDigest: b }] });
  });
  it.each([b, '', null, undefined])('rejects mismatched or invalid owner pin %s', pin => {
    const s = fixture();
    expect(readAquiferPlanEvidence({ ...s, source_digests: { aquifer_allocation_digest: pin } }, 'pivot-a')).toEqual({ kind: 'invalid' });
  });
  it('rejects allocation without owner pin or source map', () => {
    const s = fixture();
    for (const source_digests of [{}, undefined, []]) {
      expect(readAquiferPlanEvidence({ ...s, source_digests }, 'pivot-a')).toEqual({ kind: 'invalid' });
    }
  });
  it('rejects a pin without its allocation', () => {
    const { field_id, source_digests } = fixture();
    expect(readAquiferPlanEvidence({ field_id, source_digests }, 'pivot-a')).toEqual({ kind: 'invalid' });
    expect(readAquiferPlanEvidence({ field_id, source_digests: {} }, 'pivot-a')).toEqual({ kind: 'not_reported' });
    // A source map that is no map, or a pin that names nothing, is refused evidence, not silence.
    for (const malformed of [[], 'sources', { aquifer_allocation_digest: undefined }]) {
      expect(readAquiferPlanEvidence({ field_id, source_digests: malformed }, 'pivot-a')).toEqual({ kind: 'invalid' });
    }
  });
  const cases: [string, (s: Fixture) => void][] = [
    ['schedule field', s => { s.field_id = 'pivot-b'; }],
    ['plan field', s => { s.aquifer_allocation.field_id = 'pivot-b'; }],
    ['period field', s => { s.aquifer_allocation.periods[1].field_id = 'pivot-b'; }],
    ['synthetic authority', s => { s.aquifer_allocation.periods[0].budget_kind = 'declared_synthetic'; }],
    ['plan authority', s => { s.aquifer_allocation.operational_authority = false; }],
    ['period authority', s => { s.aquifer_allocation.periods[1].operational_authority = false; }],
    ['plan digest', s => { s.aquifer_allocation.digest = ''; }],
    ['period pin', s => { s.aquifer_allocation.periods[0].budget_digest = 'bad'; }],
    ['authority ref', s => { s.aquifer_allocation.periods[0].authority_ref = ''; }],
    ['gap', s => { s.aquifer_allocation.periods[1].window_start = '2026-12-14T12:01:00Z'; }],
    ['overlap', s => { s.aquifer_allocation.periods[1].window_start = start; }],
    ['truncated window', s => { s.aquifer_allocation.periods.pop(); s.aquifer_allocation.remaining_m3 = '540.000000'; }],
    ['unbounded amount', s => { s.aquifer_allocation.remaining_m3 = '1e999'; }],
    ['negative amount', s => { s.aquifer_allocation.periods[0].remaining_m3 = s.aquifer_allocation.remaining_m3 = '-1'; }],
    ['wrong rule', s => { s.aquifer_allocation.binding_rule = 'sum'; }],
    ['unzoned start', s => { s.aquifer_allocation.window_start = '2026-12-14T00:00:00'; }],
    ['uppercase plan digest', s => { s.aquifer_allocation.digest = s.source_digests.aquifer_allocation_digest = 'A'.repeat(64); }],
    ['uppercase period pin', s => { s.aquifer_allocation.periods[0].budget_digest = 'B'.repeat(64); }],
    ['uppercase period digest', s => { s.aquifer_allocation.periods[1].digest = 'C'.repeat(64); }],
    ['plan figure above the smallest period', s => { s.aquifer_allocation.remaining_m3 = '540.000000'; }],
    ['plan figure equal to a later, larger period', s => {
      s.aquifer_allocation.periods[0].remaining_m3 = '1.000000';
      s.aquifer_allocation.remaining_m3 = s.aquifer_allocation.periods[1].remaining_m3 = '540.000000';
    }],
    ['plan figure below every period', s => { s.aquifer_allocation.periods[1].remaining_m3 = '1.000000'; }],
  ];
  it.each(cases)('rejects invalid %s', (_name, mutate) => {
    const s = fixture(); mutate(s);
    expect(readAquiferPlanEvidence(s, 'pivot-a')).toEqual({ kind: 'invalid' });
  });
  it('finds the smallest period when it comes first', () => {
    const s = fixture();
    s.aquifer_allocation.periods[0].remaining_m3 = '0E-6';
    s.aquifer_allocation.periods[1].remaining_m3 = '540.000000';
    expect(readAquiferPlanEvidence(s, 'pivot-a')).toMatchObject({ kind: 'available', remaining: '0E-6' });
  });
  it('orders period figures as numbers, not as text', () => {
    const s = fixture();
    s.aquifer_allocation.periods[0].remaining_m3 = s.aquifer_allocation.remaining_m3 = '9.000000';
    s.aquifer_allocation.periods[1].remaining_m3 = '10.000000';
    expect(readAquiferPlanEvidence(s, 'pivot-a')).toMatchObject({ kind: 'available', remaining: '9.000000' });
  });
  it('accepts the smallest period written in another Decimal form and keeps the plan text', () => {
    const s = fixture(); s.aquifer_allocation.periods[1].remaining_m3 = '0.000000';
    expect(readAquiferPlanEvidence(s, 'pivot-a')).toMatchObject({ kind: 'available', remaining: '0E-6' });
  });
  it('rejects present but null evidence', () => expect(readAquiferPlanEvidence({ ...fixture(), aquifer_allocation: null }, 'pivot-a')).toEqual({ kind: 'invalid' }));
});
