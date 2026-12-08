import { describe, expect, it } from 'vitest';
import { readLifecycleEvidence } from './energyLifecycleEvidence';

function fixture() {
  const options = ['grid', 'diesel', 'solar'].map(source => ({
    source, source_ref: 'quote-' + source, annual_delivered_m3: 50000, annual_energy_kwh: 10000,
    derived_from: null as object | null,
  }));
  const input = { currency: 'YER', horizon_years: 10, discount_rate: 0.05, baseline: 'grid', options };
  const quantity = (value: number) => ({ basis: 'manual', value, derivation_digest: '', limitations: [] as string[] });
  const data = { area_ha: 50, lifecycle_scenario: { ...input, options: options.map(o => ({
    source: o.source, assumptions: { ...o },
    quantity_provenance: { annual_delivered_m3: quantity(50000), annual_energy_kwh: quantity(10000) },
    traceability_digest: 'a'.repeat(64), comparable_water_service: true,
    capex: 100, annual_opex: 20, discounted_cost: 300, incremental_roi_pct: null as number | null,
  })) } };
  return { input, data };
}

describe('energy lifecycle owner evidence', () => {
  const invalid: [string, (f: ReturnType<typeof fixture>) => void][] = [
    ['wrong area', f => { f.data.area_ha = 100; }],
    ['wrong currency', f => { f.data.lifecycle_scenario.currency = 'USD'; }],
    ['duplicate source', f => { f.data.lifecycle_scenario.options[2].source = 'grid'; }],
    ['missing provenance', f => { Reflect.deleteProperty(f.data.lifecycle_scenario.options[0], 'quantity_provenance'); }],
    ['wrong reference', f => { f.data.lifecycle_scenario.options[0].assumptions.source_ref = 'other'; }],
    ['different manual water', f => {
      const row = f.data.lifecycle_scenario.options[0];
      row.assumptions.annual_delivered_m3 = 60000;
      row.quantity_provenance.annual_delivered_m3.value = 60000;
    }],
    ['ROI on incomparable water', f => {
      const row = f.data.lifecycle_scenario.options[1];
      row.comparable_water_service = false;
      row.incremental_roi_pct = 5;
    }],
    ['missing digest', f => { Reflect.deleteProperty(f.data.lifecycle_scenario.options[0], 'traceability_digest'); }],
  ];
  it.each(invalid)('rejects %s', (_name, mutate) => {
    const f = fixture();
    mutate(f);
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
  it('retains the manual water, energy and reference', () => {
    const f = fixture();
    const result = readLifecycleEvidence(f.data, 50, f.input);
    expect(result?.options[0]).toMatchObject({ water: { basis: 'manual', value: 50000 }, energy: { basis: 'manual', value: 10000 }, sourceRef: 'quote-grid' });
  });
  it('keeps an incomparable estimate but withholds ROI', () => {
    const f = fixture();
    f.data.lifecycle_scenario.options[1].comparable_water_service = false;
    expect(readLifecycleEvidence(f.data, 50, f.input)?.options[1]).toMatchObject({ comparableWaterService: false, incremental_roi_pct: null });
  });
  it('retains derived quantity limitations without implying measured data', () => {
    const f = fixture();
    f.input.options[0].derived_from = {};
    for (const q of Object.values(f.data.lifecycle_scenario.options[0].quantity_provenance)) {
      q.basis = 'derived';
      q.derivation_digest = 'b'.repeat(64);
      q.limitations = ['inline_result_not_platform_verified'];
    }
    expect(readLifecycleEvidence(f.data, 50, f.input)?.options[0].water).toMatchObject({
      basis: 'derived', limitations: ['inline_result_not_platform_verified'],
    });
  });
});
