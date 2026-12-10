// Carrier #1788 (lab receipt 1788-v4, P4): the scenario's own input_basis must match what was
// submitted even when the echoed inputs do, because the card reports the scenario's basis.
import { describe, expect, it } from 'vitest';
import { matchesPumpingCostSubject, solarReferenceMessage } from './pumpingCostEvidence';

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

describe('solar pumping estimate preserves aquifer depletion evidence', () => {
  const inputs = { ...submitted, pump_type: 'solar' };
  const solar = (warning: unknown, status = 'estimated') => ({
    area_ha: 50, water_cost_scenario: {
      source_ref: inputs.source_ref, input_basis: inputs.input_basis, inputs, status,
      estimate: { per_m3: { depletion_warning: warning } },
    },
  });
  it.each([undefined, false, 'true', 1, null])('refuses lost or invalid warning %j', warning => {
    expect(matchesPumpingCostSubject(solar(warning), 50, inputs)).toBe(false);
  });
  it('accepts the explicit warning on the matching subject', () => {
    expect(matchesPumpingCostSubject(solar(true), 50, inputs)).toBe(true);
    expect(matchesPumpingCostSubject(solar(true), 50, { ...inputs, source_ref: 'fixture:pivot-b' })).toBe(false);
  });
  it('allows the matching explicit not_evaluated status', () => {
    expect(matchesPumpingCostSubject(solar(undefined, 'not_evaluated'), 50, inputs)).toBe(true);
  });
});

describe('solar annual pricing reference is diagnostic only', () => {
  const comparison = {
    basis: 'dust_and_depth_adjusted_pricing_reference',
    annual_reference_m3: 40000,
    capacity_verified: false,
  };
  it.each(['exceeds_reference', 'within_reference'])('explains %s without asserting capacity', status => {
    const message = solarReferenceMessage({ solar_reference_comparison: { ...comparison, status } });
    expect(message.startsWith(status === 'exceeds_reference' ? 'يتجاوز حجم الضخ الموسمي' : 'لا يتجاوز حجم الضخ الموسمي')).toBe(true);
    expect(message).toContain('40000');
    expect(message).toContain('ليست قدرة مقاسة أو ميزانية سحب مشتركة');
  });
  it.each([undefined, { ...comparison, capacity_verified: true }, { ...comparison, annual_reference_m3: -1 }, { ...comparison, basis: 'measured' }])('does not imply capacity for invalid or legacy evidence %j', evidence => {
    expect(solarReferenceMessage({ solar_reference_comparison: evidence })).toContain('غير متاحة');
  });
});
