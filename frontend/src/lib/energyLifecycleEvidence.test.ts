import { describe, expect, it } from 'vitest';
import { bindLifecycleField, readLifecycleEvidence } from './energyLifecycleEvidence';

function fixture() {
  const options = ['grid', 'diesel', 'solar'].map(source => ({
    source, source_ref: 'quote-' + source, annual_delivered_m3: 50000, annual_energy_kwh: 10000,
    derived_from: null as object | null, annual_maintenance: 20, energy_price_per_kwh: 0.1,
    boq: [{ item: 'pump', unit: 'each', quantity: 1, unit_price: 100, service_life_years: 10 }],
  }));
  const input = { currency: 'YER', horizon_years: 10, discount_rate: 0.05, baseline: 'grid', options };
  const quantity = (value: number) => ({ basis: 'manual', value, derivation_digest: '', limitations: [] as string[] });
  const data = { area_ha: 50, lifecycle_scenario: { ...input, shared_boq_lines: [], options: options.map(o => ({
    source: o.source, assumptions: structuredClone(o),
    boq_lines: [{ basis: 'quoted', ...o.boq[0], amount: 100 }],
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
});

describe('energy lifecycle simulation period evidence', () => {
  function derivedFixture() {
    const f = fixture();
    const periods = [
      { source_kind: 'hourly_energy_aware_mpc', source_digest: 'b'.repeat(64), source_ref: 'schedule-pivot-a', represented_hours_per_year: 1000 },
      { source_kind: 'reservoir_booster_hourly_plan', source_digest: 'c'.repeat(64), source_ref: 'reservoir-plan', represented_hours_per_year: 500, result: { synthetic: true } },
    ];
    const method = 'representative_period_scaling.v1';
    Object.assign(f.input.options[0], { annual_delivered_m3: null, annual_energy_kwh: null, derived_from: { method, periods } });
    const rows = periods.map((p, i) => ({ ...p, source_custody: i ? 'caller_supplied' : 'stored_tenant_record',
      received_content_digest: 'd'.repeat(64), source_content_verified: !i }));
    const basis = { method, derivation_digest: 'e'.repeat(64), source_digests: periods.map(p => p.source_digest),
      unverified_source_digests: ['c'.repeat(64)], caller_supplied_unverified_fields: {},
      limitations: ['inline_result_not_platform_verified', 'unrepresented_hours_assumed_zero_irrigation'] };
    const derivation = { ...structuredClone(basis), periods: structuredClone(rows), annual_water_m3: 50000, annual_energy_kwh: 10000 };
    const water = { basis: 'derived', value: 50000, ...structuredClone(basis) };
    const energy = { basis: 'derived', value: 10000, ...structuredClone(basis) };
    const provenance = f.data.lifecycle_scenario.options[0].quantity_provenance;
    Object.assign(provenance, { annual_delivered_m3: water, annual_energy_kwh: energy, derivation });
    return { ...f, derivation, water, energy, provenance };
  }
  const invalid: [string, (f: ReturnType<typeof derivedFixture>) => void][] = [
    ['different digest', f => { f.derivation.periods[0].source_digest = 'f'.repeat(64); }],
    ['different reference', f => { f.derivation.periods[0].source_ref = 'schedule-pivot-b'; }],
    ['different hours', f => { f.derivation.periods[0].represented_hours_per_year = 2000; }],
    ['wrong custody', f => { f.derivation.periods[1].source_custody = 'stored_tenant_record'; }],
    ['missing derivation', f => { Reflect.deleteProperty(f.provenance, 'derivation'); }],
    ['split derivation', f => { f.energy.derivation_digest = 'f'.repeat(64); }],
    ['wrong source list', f => { f.water.source_digests = []; }],
    ['wrong limitations', f => { f.energy.limitations = []; }],
  ];
  it.each(invalid)('rejects %s', (_name, mutate) => {
    const f = derivedFixture();
    mutate(f);
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
  it('binds the selected field and rejects wrong or missing owner subject', () => {
    const f = derivedFixture();
    const scoped = bindLifecycleField(f.input, 'pivot-a');
    expect(scoped?.expected_mpc_field_id).toBe('pivot-a');
    expect(bindLifecycleField({ ...f.input, expected_mpc_field_id: 'pivot-b' }, 'pivot-a')).toBeNull();
    expect(bindLifecycleField(f.input)).toBeNull();
    expect(readLifecycleEvidence(f.data, 50, scoped)).toBeNull();
    Object.assign(f.derivation.periods[0], { subject: { field_id: 'pivot-b' } });
    expect(readLifecycleEvidence(f.data, 50, scoped)).toBeNull();
    Object.assign(f.derivation.periods[0], { subject: { field_id: 'pivot-a' } });
    expect(readLifecycleEvidence(f.data, 50, scoped)).not.toBeNull();
  });
  it('does not invent an MPC binding for a manual scenario', () => {
    const f = fixture();
    expect(bindLifecycleField(f.input, 'pivot-a')).toBe(f.input);
    expect(bindLifecycleField({ ...f.input, expected_mpc_field_id: 'pivot-a' }, 'pivot-a')).toBeNull();
  });
  it('consumes both period records and retains custody and limitations', () => {
    const f = derivedFixture();
    const result = readLifecycleEvidence(f.data, 50, f.input);
    expect(result?.options[0].derivation?.periods.map(p => [p.sourceRef, p.custody, p.representedHours, p.contentVerified])).toEqual([
      ['schedule-pivot-a', 'stored_tenant_record', 1000, true], ['reservoir-plan', 'caller_supplied', 500, false],
    ]);
    expect(result?.options[0].water.limitations).toEqual(f.water.limitations);
    expect(result?.options[1].derivation).toBeNull();
  });
});

describe('energy lifecycle capital evidence', () => {
  const capitalFixture = () => {
    const f = fixture();
    const item = { item_code: 'earthwork_cut', unit: 'm3', quantity: 10, source_digest: 'b'.repeat(64), source_ref: 'survey-1' };
    const rate = { item_code: 'earthwork_cut', unit: 'm3', unit_price: 5, service_life_years: 20, source_ref: 'quote-earth' };
    const shared = { basis: 'quantity_item', scope: 'scenario', item: item.item_code, item_code: item.item_code,
      unit: item.unit, quantity: item.quantity, unit_price: rate.unit_price, service_life_years: rate.service_life_years,
      amount: 50, quantity_source_digest: item.source_digest, quantity_source_ref: item.source_ref, rate_source_ref: rate.source_ref };
    const input = { ...f.input, shared_quantity_items: [item], shared_unit_rates: [rate] };
    const options = f.data.lifecycle_scenario.options.map(o => ({
      ...o, boq_lines: [...o.boq_lines, structuredClone(shared)],
    }));
    const data = { ...f.data, lifecycle_scenario: { ...f.data.lifecycle_scenario, options, shared_boq_lines: [shared] } };
    return { input, data };
  };
  const invalid: [string, (f: ReturnType<typeof capitalFixture>) => void][] = [
    ['changed tariff', f => { f.data.lifecycle_scenario.options[0].assumptions.energy_price_per_kwh = 0.2; }],
    ['changed maintenance', f => { f.data.lifecycle_scenario.options[0].assumptions.annual_maintenance = 999; }],
    ['changed quote BOQ', f => { f.data.lifecycle_scenario.options[0].assumptions.boq[0].unit_price = 500; }],
    ['changed shared rate reference', f => {
      f.data.lifecycle_scenario.shared_boq_lines[0].rate_source_ref = 'foreign';
      for (const row of f.data.lifecycle_scenario.options) Object.assign(row.boq_lines[1], { rate_source_ref: 'foreign' });
    }],
    ['missing shared line in option', f => { f.data.lifecycle_scenario.options[1].boq_lines.pop(); }],
    ['missing quoted line', f => { f.data.lifecycle_scenario.options[0].boq_lines.shift(); }],
  ];
  it.each(invalid)('rejects %s', (_name, mutate) => {
    const f = capitalFixture();
    mutate(f);
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
  it('retains shared capital once and separately from each option', () => {
    const f = capitalFixture();
    const result = readLifecycleEvidence(f.data, 50, f.input);
    expect(result?.sharedCapital).toHaveLength(1);
    expect(result?.sharedCapital[0]).toMatchObject({ rateSourceRef: 'quote-earth', quantitySourceRef: 'survey-1', quantitySourceDigest: 'b'.repeat(64) });
    expect(result?.options[0].capital).toHaveLength(1);
    expect(result?.options[0].capital[0].item).toBe('pump');
  });
  it('accepts the owner default null for an omitted optional quantity source reference', () => {
    const f = capitalFixture();
    const item = { item_code: 'pipe', unit: 'm', quantity: 2, source_digest: 'c'.repeat(64) };
    const rate = { item_code: 'pipe', unit: 'm', unit_price: 25, service_life_years: 20, source_ref: 'pipe-quote' };
    Object.assign(f.input.options[0], { quantity_items: [item], unit_rates: [rate] });
    const row = f.data.lifecycle_scenario.options[0];
    Object.assign(row.assumptions, { quantity_items: [{ ...item, source_ref: null }], unit_rates: [rate] });
    const priced = { basis: 'quantity_item', scope: 'option', item: 'pipe', item_code: 'pipe', unit: 'm', quantity: 2,
      unit_price: 25, service_life_years: 20, amount: 50, quantity_source_digest: item.source_digest,
      quantity_source_ref: null, rate_source_ref: rate.source_ref };
    row.boq_lines.splice(1, 0, priced);
    const result = readLifecycleEvidence(f.data, 50, f.input);
    expect(result?.options[0].capital[1]).toMatchObject({ quantitySourceDigest: item.source_digest, rateSourceRef: rate.source_ref });
    expect(result?.options[0].capital[1].quantitySourceRef).toBeUndefined();
  });
});
