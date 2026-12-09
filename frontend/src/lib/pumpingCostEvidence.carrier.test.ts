// Carrier #1788 (lab receipt 1788-v4, P4): the scenario's own input_basis must match what was
// submitted even when the echoed inputs do, because the card reports the scenario's basis.
import { describe, expect, it } from 'vitest';
import { matchesPumpingCostSubject } from './pumpingCostEvidence';

const submitted = { pump_type: 'grid', seasonal_volume_m3_per_ha: 3000, input_basis: 'synthetic', source_ref: 'fixture:pivot-a' };
const response = (basis: unknown, inputs: Record<string, unknown> = { ...submitted }) => ({
  area_ha: 50, water_cost_scenario: { source_ref: submitted.source_ref, input_basis: basis, inputs },
});

describe('pumping estimate subject: declared basis', () => {
  it('accepts the exact echo', () => {
    expect(matchesPumpingCostSubject(response('synthetic'), 50, submitted)).toBe(true);
  });
  it.each(['operator_estimate', 'measured', '', null, undefined])('refuses a scenario basis %j that differs from the submitted one', basis => {
    expect(matchesPumpingCostSubject(response(basis), 50, submitted)).toBe(false);
  });
  it('refuses echoed inputs whose basis differs even when the scenario basis matches', () => {
    expect(matchesPumpingCostSubject(response('synthetic', { ...submitted, input_basis: 'measured' }), 50, submitted)).toBe(false);
  });
});
