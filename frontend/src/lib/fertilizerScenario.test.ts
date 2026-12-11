import { describe, expect, it } from 'vitest';
import { buildFertilizerScenario, acceptedFertilizerEstimate, sameFertilizerEvidence, matchesFertilizerQuoteTotals } from './fertilizerScenario';

const form = {
  input_basis: 'synthetic' as const, source_ref: 'synthetic:wheat-season-1',
  nutrient_basis: 'N' as const, target_yield_t_ha: '6', uptake_kg_per_t: '25',
  soil_supply_kg_ha: '30', fertilizer_grade_pct: '46', use_efficiency: '0.75',
};

describe('manual 4R fertilizer scenario', () => {
  it('sends explicit assumptions to the existing API without a field or invented values', () => {
    expect(buildFertilizerScenario(form)).toEqual({
      ...form, target_yield_t_ha: 6, uptake_kg_per_t: 25, soil_supply_kg_ha: 30,
      fertilizer_grade_pct: 46, use_efficiency: 0.75,
    });
    expect(buildFertilizerScenario({ ...form, soil_supply_kg_ha: '' })).toBeNull();
    expect(buildFertilizerScenario({ ...form, soil_supply_kg_ha: '0' })?.soil_supply_kg_ha).toBe(0);
    expect(buildFertilizerScenario({ ...form, source_ref: ' ' })).toBeNull();
  });

  it('displays only a matching, explicitly non-authoritative server estimate', () => {
    const input = buildFertilizerScenario(form)!;
    const result = {
      status: 'estimated', inputs: input,
      estimate: { crop_demand_kg_ha: 150, net_nutrient_kg_ha: 120,
        nutrient_to_apply_kg_ha: 160, product_kg_ha: 347.83 },
      source_ref_verified: false, lab_supported: false,
      execution_authorized: false, local_compliance_evaluated: false,
    };
    expect(acceptedFertilizerEstimate(result, input)).toEqual(result.estimate);
    expect(acceptedFertilizerEstimate({ ...result, execution_authorized: true }, input)).toBeNull();
    expect(acceptedFertilizerEstimate({ ...result, inputs: { ...input, soil_supply_kg_ha: 0 } }, input)).toBeNull();
    expect(acceptedFertilizerEstimate({ ...result, estimate: { ...result.estimate, product_kg_ha: Infinity } }, input)).toBeNull();
    expect(acceptedFertilizerEstimate(undefined, input)).toBeNull();
  });
});

describe('district-bound fertilizer planning', () => {
  const input = buildFertilizerScenario({ ...form, district_id: ' fixture_district ', crop: 'wheat', cultivar: 'fixture_variety' })!;
  const calibration = {
    status: 'resolved', district_id: 'fixture_district', crop: 'wheat', variety_requested: 'fixture_variety',
    tier: 'district_variety', calibration_status: 'validated', locally_calibrated: true,
    seasonal_demand_factor: 1.2, sources: ['fixture:crop-card', 'fixture:calibration'], stages: [{ stage: 'initial' }],
  };
  const response = {
    status: 'estimated', inputs: JSON.parse(JSON.stringify(input)), district_calibration: calibration,
    estimate: { crop_demand_kg_ha: 180, net_nutrient_kg_ha: 150, nutrient_to_apply_kg_ha: 200, product_kg_ha: 434.78 },
    source_ref_verified: false, lab_supported: false, execution_authorized: false, local_compliance_evaluated: false,
  };
  it('passes explicit district and refuses a partial selection', () => {
    expect(input.district).toEqual({ district_id: 'fixture_district', crop: 'wheat', cultivar: 'fixture_variety' });
    expect(buildFertilizerScenario({ ...form, cultivar: 'fixture_variety' })).toBeNull();
  });
  it('accepts a matching JSON echo and requires the resolved calibration', () => {
    expect(acceptedFertilizerEstimate(response, input)).toEqual(response.estimate);
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: undefined }, input)).toBeNull();
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: { ...calibration, district_id: 'other' } }, input)).toBeNull();
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: { ...calibration, locally_calibrated: false } }, input)).toBeNull();
    const manual = buildFertilizerScenario(form)!;
    expect(acceptedFertilizerEstimate({ ...response, inputs: manual }, manual)).toBeNull();
  });
  it.each(['maize', 'sorghum', ' wheat ', 'WHEAT', 'قمح', ''])(
    'rejects calibration whose canonical crop differs: %s', crop => {
      expect(acceptedFertilizerEstimate({ ...response, district_calibration: { ...calibration, crop } }, input)).toBeNull();
    },
  );
  it.each([{ sources: [] }, { sources: ['fixture:crop-card'] }])('rejects validated calibration without both source entries: %j', ({ sources }) => {
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: { ...calibration, sources } }, input)).toBeNull();
  });
  it('requires crop-card provenance for an uncalibrated baseline', () => {
    const baseline = { ...calibration, tier: 'card_baseline', calibration_status: 'uncalibrated',
      locally_calibrated: false, seasonal_demand_factor: 1, sources: ['fixture:crop-card'] };
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: baseline }, input)).toEqual(response.estimate);
    expect(acceptedFertilizerEstimate({ ...response, district_calibration: { ...baseline, sources: [] } }, input)).toBeNull();
  });
  it('refuses a variety-specific calibration without a requested cultivar', () => {
    const generic = buildFertilizerScenario({ ...form, district_id: 'fixture_district', crop: 'wheat' })!;
    const result = { ...response, inputs: generic, district_calibration: { ...calibration, variety_requested: null } };
    expect(acceptedFertilizerEstimate(result, generic)).toBeNull();
    expect(acceptedFertilizerEstimate({ ...result, district_calibration: {
      ...result.district_calibration, tier: 'district_generic',
    } }, generic)).toEqual(response.estimate);
  });
  it('rejects changed source evidence while allowing JSON object key reordering', () => {
    expect(sameFertilizerEvidence(calibration, { ...calibration, sources: ['fixture:crop-card', 'fixture:new'] })).toBe(false);
    expect(sameFertilizerEvidence(calibration, Object.fromEntries(Object.entries(calibration).reverse()))).toBe(true);
  });
});

describe('server quote totals', () => {
  const estimate = { crop_demand_kg_ha: 150, net_nutrient_kg_ha: 120,
    nutrient_to_apply_kg_ha: 160, product_kg_ha: 347.83 };
  const quantity = estimate.product_kg_ha * 50;
  it('accepts exact totals including an explicit zero price', () => {
    expect(matchesFertilizerQuoteTotals(estimate, 50, 2, quantity, quantity * 2)).toBe(true);
    expect(matchesFertilizerQuoteTotals(estimate, 50, 0, quantity, 0)).toBe(true);
  });
  it('rejects incorrect quantity even if its price is internally consistent', () => {
    expect(matchesFertilizerQuoteTotals(estimate, 50, 2, quantity + 1, (quantity + 1) * 2)).toBe(false);
  });
  it('rejects an incorrect cost with the correct quantity', () => {
    expect(matchesFertilizerQuoteTotals(estimate, 50, 2, quantity, quantity * 2 + 1)).toBe(false);
  });
  it('rejects non-finite totals', () => {
    expect(matchesFertilizerQuoteTotals(estimate, 50, 2, Infinity, Infinity)).toBe(false);
  });
});
