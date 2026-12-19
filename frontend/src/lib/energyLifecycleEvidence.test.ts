import { describe, expect, it } from 'vitest';
import { selectLifecycleMpcSeason, attachNetworkPlan, matchesAttachedNetworkPlan, attachStoredMpc, bindLifecycleField, canAttachStoredMpc, readLifecycleEvidence as readTenantLifecycleEvidence, scopeComparisonMatchesPeriods } from './energyLifecycleEvidence';

// All calls model the tenant captured by the authenticated workspace.
const readLifecycleEvidence = (data: unknown, areaHa: number, submitted: unknown, tenantId = 'tenant-a') =>
  readTenantLifecycleEvidence(data, areaHa, submitted, tenantId);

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
      { source_kind: 'reservoir_booster_hourly_plan', source_digest: 'c'.repeat(64), source_ref: 'reservoir-plan', represented_hours_per_year: 500, result: { synthetic: true, selected_machines: [{ field_id: 'pivot-a' }] } },
    ];
    const method = 'representative_period_scaling.v1';
    Object.assign(f.input.options[0], { annual_delivered_m3: null, annual_energy_kwh: null, derived_from: { method, periods } });
    const rows = periods.map((p, i) => ({ ...p, source_custody: i ? 'caller_supplied' : 'stored_tenant_record',
      received_content_digest: 'd'.repeat(64), source_content_verified: !i,
      energy_scope: i ? 'booster_pump_only' : 'irrigation_capability_specific_energy',
      subject: i ? { field_id: 'pivot-a', plan_source_ref: 'reservoir-plan', start_at: '2026-11-02T00:00:00Z', status: 'pass' } :
        { tenant_id: 'tenant-a', field_id: 'pivot-a', season_id: 'wheat-2026', horizon_start: '2026-11-01T00:00:00Z', solver_version: 'mpc-v1', status: 'verified' } }));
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
    const subject = f.derivation.periods[0].subject;
    Reflect.deleteProperty(f.derivation.periods[0], 'subject');
    expect(readLifecycleEvidence(f.data, 50, scoped)).toBeNull();
    Object.assign(f.derivation.periods[0], { subject: { ...subject, field_id: 'pivot-b' } });
    expect(readLifecycleEvidence(f.data, 50, scoped)).toBeNull();
    Object.assign(f.derivation.periods[0], { subject });
    expect(readLifecycleEvidence(f.data, 50, scoped)).not.toBeNull();
  });
  it.each(['tenant-b', '', null, undefined])('rejects a same-field MPC subject with tenant %s', tenant => {
    const f = derivedFixture();
    Object.assign(f.derivation.periods[0].subject, { tenant_id: tenant });
    expect(readLifecycleEvidence(f.data, 50, bindLifecycleField(f.input, 'pivot-a'))).toBeNull();
  });
  it('binds the MPC subject to the authenticated tenant, not a tenant in editable JSON', () => {
    const f = derivedFixture();
    const scoped = bindLifecycleField(f.input, 'pivot-a');
    expect(readLifecycleEvidence(f.data, 50, scoped, 'tenant-a')).not.toBeNull();
    expect(readLifecycleEvidence(f.data, 50, { ...scoped, tenant_id: 'tenant-a' }, 'tenant-b')).toBeNull();
    expect(readLifecycleEvidence(f.data, 50, scoped, '')).toBeNull();
  });
  it('applies tenant binding to inline MPC periods as well as stored references', () => {
    const f = derivedFixture();
    const input = f.input.options[0].derived_from as { periods: { result?: object }[] };
    input.periods[0].result = { synthetic: true };
    f.derivation.periods[0].source_custody = 'caller_supplied';
    const scoped = bindLifecycleField(f.input, 'pivot-a');
    expect(readLifecycleEvidence(f.data, 50, scoped)).not.toBeNull();
    Object.assign(f.derivation.periods[0].subject, { tenant_id: 'tenant-b' });
    expect(readLifecycleEvidence(f.data, 50, scoped)).toBeNull();
  });
  it('consumes the owner field, season, horizon and energy boundary without inventing reservoir ownership or season', () => {
    const f = derivedFixture();
    const result = readLifecycleEvidence(f.data, 50, bindLifecycleField(f.input, 'pivot-a'));
    expect(result?.options[0].derivation?.periods).toMatchObject([
      { energyScope: 'irrigation_capability_specific_energy', ownerSubject: { fieldId: 'pivot-a', seasonId: 'wheat-2026',
        windowStart: '2026-11-01T00:00:00Z', solverVersion: 'mpc-v1', planSourceRef: null, status: 'verified' } },
      { energyScope: 'booster_pump_only', ownerSubject: { fieldId: 'pivot-a', seasonId: null,
        windowStart: '2026-11-02T00:00:00Z', solverVersion: null, planSourceRef: 'reservoir-plan', status: 'pass' } },
    ]);
  });
  it('binds declared booster fields to the workspace and the returned evidence', () => {
    const f = derivedFixture();
    expect(bindLifecycleField(f.input, 'pivot-a')).not.toBeNull();
    expect(bindLifecycleField(f.input, 'pivot-b')).toBeNull();
    expect(readTenantLifecycleEvidence(f.data, 50, f.input, 'tenant-a', 'pivot-b')).toBeNull();
    Object.assign(f.derivation.periods[1].subject, { field_id: 'pivot-b' });
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
    Object.assign(f.derivation.periods[1].subject, { field_id: 'pivot-a' });
    f.derivation.periods[1].source_content_verified = true;
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
  it('rejects conflicting machine aliases and unbound plans in a field workspace', () => {
    const f = derivedFixture();
    const periods = (f.input.options[0].derived_from as { periods: { result?: object }[] }).periods;
    Object.assign(periods[1].result!, { selected_pivots: [{ field_id: 'pivot-b' }] });
    expect(bindLifecycleField(f.input, 'pivot-a')).toBeNull();
    periods[1].result = { selected_machines: [], selected_pivots: [] };
    expect(bindLifecycleField(f.input, 'pivot-a')).toBeNull();
  });
  it('consumes mixed owner periods and rejects an inconsistent ROI claim', () => {
    const f = derivedFixture();
    for (const row of f.data.lifecycle_scenario.options) {
      Object.assign(row, { energy_scope_comparison: 'different_or_mixed_scope' });
    }
    const accepted = readLifecycleEvidence(f.data, 50, f.input);
    expect(accepted?.options.map(row => row.energyScopeComparison)).toEqual([
      'different_or_mixed_scope', 'different_or_mixed_scope', 'different_or_mixed_scope',
    ]);
    const row = f.data.lifecycle_scenario.options[1];
    Object.assign(row, { energy_scope_comparison: 'manual_scope_unverified', incremental_roi_pct: 10 });
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
    Object.assign(row, { energy_scope_comparison: 'same_declared_scope', incremental_roi_pct: 10 });
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
  it('keeps an explicitly missing season unknown', () => {
    const f = derivedFixture();
    Object.assign(f.derivation.periods[0].subject, { season_id: null });
    expect(readLifecycleEvidence(f.data, 50, f.input)?.options[0].derivation?.periods[0].ownerSubject.seasonId).toBeNull();
  });
  it.each(['scope', 'subject', 'season', 'horizon'])('rejects invalid owner %s', fault => {
    const f = derivedFixture();
    if (fault === 'scope') f.derivation.periods[1].energy_scope = 'irrigation_capability_specific_energy';
    if (fault === 'subject') Reflect.deleteProperty(f.derivation.periods[1], 'subject');
    if (fault === 'season') Object.assign(f.derivation.periods[0].subject, { season_id: { id: 'wheat' } });
    if (fault === 'horizon') Reflect.deleteProperty(f.derivation.periods[0].subject, 'horizon_start');
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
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

describe('owner energy scope comparison', () => {
  it.each([
    ['manual_scope_unverified', 10, 'manual_scope_unverified', 10],
    [undefined, 10, 'not_reported', null],
    [undefined, null, 'not_reported', null],
  ] as const)('consumes %s and qualifies ROI', (scope, roi, expectedScope, expectedRoi) => {
    const f = fixture();
    const row = f.data.lifecycle_scenario.options[1];
    if (scope !== undefined) Object.assign(row, { energy_scope_comparison: scope });
    row.incremental_roi_pct = roi;
    expect(readLifecycleEvidence(f.data, 50, f.input)?.options[1]).toMatchObject({
      energyScopeComparison: expectedScope, incremental_roi_pct: expectedRoi,
    });
  });
  it.each([
    ['different_or_mixed_scope', 10],
    ['different_or_mixed_scope', null],
    ['same_declared_scope', 10],
    ['made_up', null],
    [null, null],
    [{}, null],
  ] as const)('rejects contradictory or malformed scope %s', (scope, roi) => {
    const f = fixture();
    const row = f.data.lifecycle_scenario.options[1];
    Object.assign(row, { energy_scope_comparison: scope });
    row.incremental_roi_pct = roi;
    expect(readLifecycleEvidence(f.data, 50, f.input)).toBeNull();
  });
});

describe('owner scope claim consistency with owner periods', () => {
  const m = 'irrigation_capability_specific_energy';
  const b = 'booster_pump_only';
  it.each([
    ['same_declared_scope', [], [], false],
    ['same_declared_scope', [m,b], [m,b], false],
    ['same_declared_scope', [m], [b], false],
    ['manual_scope_unverified', [m,b], [], false],
    ['manual_scope_unverified', [m], [m], false],
    ['different_or_mixed_scope', [m], [m], false],
    ['different_or_mixed_scope', [], [], false],
    ['same_declared_scope', [m,m], [m], true],
    ['different_or_mixed_scope', [m,b], [m,b], true],
    ['different_or_mixed_scope', [m], [b], true],
    ['manual_scope_unverified', [m], [], true],
    ['manual_scope_unverified', [], [], true],
    ['not_reported', [m,b], [m,b], true],
  ] as const)('checks %s against %j and %j', (claim, baseline, row, expected) => {
    expect(scopeComparisonMatchesPeriods(claim, baseline, row)).toBe(expected);
  });
});

describe('stored MPC owner recommendation to quote workflow', () => {
  const schedule = () => ({tenant_id:'tenant-a',field_id:'pivot-a',season_id:'wheat',
    facts_source:'server_owned_canonical_truth',persistence_status:'persisted',recommendation_only:true,
    execution_allowed:false,status:'verified',schedule_digest:'a'.repeat(64),horizon_hours:24});
  it('links all three quotes by stored digest, preserving prices and representing only the simulated hours', () => {
    const {input}=fixture();
    const before=structuredClone(input);
    const result=attachStoredMpc(input,schedule(),'pivot-a','tenant-a','wheat');
    expect(result).toEqual({...input,expected_mpc_field_id:'pivot-a',options:input.options.map(option=>({
      ...option,annual_delivered_m3:null,annual_energy_kwh:null,derived_from:{method:'representative_period_scaling.v1',periods:[{
        source_kind:'hourly_energy_aware_mpc',source_digest:'a'.repeat(64),source_ref:'mpc:'+'a'.repeat(64),represented_hours_per_year:24,
      }]},
    }))});
    expect(input).toEqual(before);
  });
  it.each([
    ['field_id','pivot-b'],['tenant_id','tenant-b'],['season_id',''],['season_id','previous-wheat'],['facts_source','caller'],
    ['persistence_status','not_persisted'],['recommendation_only',false],['execution_allowed',true],
    ['status','blocked'],['schedule_digest','bad'],['horizon_hours',48],
  ])('refuses owner response with invalid %s',(key,value)=>{
    expect(attachStoredMpc(fixture().input,{...schedule(),[String(key)]:value},'pivot-a','tenant-a','wheat')).toBeNull();
  });
  it.each([null, '', '  '])('refuses to link a recommendation without an active workspace season (%s)', seasonId => {
    expect(attachStoredMpc(fixture().input,schedule(),'pivot-a','tenant-a',seasonId)).toBeNull();
  });
  it('retains a degraded recommendation as a scenario, not an execution',()=>{
    expect(attachStoredMpc(fixture().input,{...schedule(),status:'degraded'},'pivot-a','tenant-a','wheat')).not.toBeNull();
  });
  it('refuses to overwrite a previously derived scenario',()=>{
    const {input}=fixture();input.options[1].derived_from={periods:[]};
    expect(canAttachStoredMpc(input,'pivot-a')).toBe(false);
    expect(attachStoredMpc(input,schedule(),'pivot-a','tenant-a','wheat')).toBeNull();
  });
  it('requires all distinct power options and an unambiguous selected field',()=>{
    const {input}=fixture();input.options[1].source='grid';
    expect(canAttachStoredMpc(input,'pivot-a')).toBe(false);
    expect(canAttachStoredMpc({...fixture().input,expected_mpc_field_id:'pivot-b'},'pivot-a')).toBe(false);
    expect(canAttachStoredMpc(fixture().input)).toBe(false);
  });
});


describe('active season for stored lifecycle recommendation', () => {
  const cases: [string, { field_id: string; season_id: string; status: string }[] | undefined, boolean, string | null][] = [
    ["single active", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"}], false, "wheat-a"],
    ["with history", [{"field_id":"pivot-a","season_id":"old","status":"closed"},{"field_id":"pivot-a","season_id":"wheat-a","status":"active"},{"field_id":"pivot-a","season_id":"new","status":"planned"}], false, "wheat-a"],
    ["foreign active", [{"field_id":"pivot-b","season_id":"wheat-b","status":"active"}], false, null],
    ["mixed field response", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"},{"field_id":"pivot-b","season_id":"wheat-b","status":"active"}], false, null],
    ["foreign closed", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"},{"field_id":"pivot-b","season_id":"old","status":"closed"}], false, null],
    ["two active", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"},{"field_id":"pivot-a","season_id":"other","status":"active"}], false, null],
    ["duplicate identity", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"},{"field_id":"pivot-a","season_id":"wheat-a","status":"closed"}], false, null],
    ["blank identity", [{"field_id":"pivot-a","season_id":" ","status":"active"}], false, null],
    ["planned only", [{"field_id":"pivot-a","season_id":"new","status":"planned"}], false, null],
    ["closed only", [{"field_id":"pivot-a","season_id":"old","status":"closed"}], false, null],
    ["unavailable", [{"field_id":"pivot-a","season_id":"wheat-a","status":"active"}], true, null],
    ["missing", undefined, false, null],
  ];
  it.each(cases)('%s', (_name, rows, unavailable, expected) => {
    expect(selectLifecycleMpcSeason('pivot-a', rows, unavailable)).toBe(expected);
  });
});

describe('direct common-duty calculator attachment', () => {
  const plan = {
    status: 'pass', content_digest: 'a'.repeat(64),
    selected_machines: [{ field_id: 'pivot-a' }], selected_pivots: [{ field_id: 'pivot-a' }],
    reservoir_balance: { hourly_scenario: { basis: 'hourly_fixed_duty_planning', source_ref: 'synthetic:window',
      hours: [{ delivered_m3: 50, energy_used_kwh: 10 }] } },
  };
  it('links the exact plan without annual extrapolation and permits price edits only', () => {
    const { input } = fixture();
    const attached = attachNetworkPlan(input, plan, 'pivot-a')!;
    const options = attached.options as Array<Record<string, unknown>>;
    expect(options).toHaveLength(3);
    for (const option of options) expect(option).toMatchObject({ annual_delivered_m3: null, annual_energy_kwh: null,
      derived_from: { periods: [{ result: plan, source_digest: plan.content_digest, source_ref: 'synthetic:window', represented_hours_per_year: 1 }] } });
    expect(input.options[0].annual_delivered_m3).toBe(50000);
    options[0].energy_price_per_kwh = 99;
    expect(matchesAttachedNetworkPlan(attached, plan, 'pivot-a')).toBe(true);
    const drift = structuredClone(attached) as typeof attached;
    const driftOptions = drift.options as Array<{ derived_from: { periods: Array<{ result: typeof plan }> } }>;
    driftOptions[1].derived_from.periods[0].result.reservoir_balance.hourly_scenario.hours[0].delivered_m3 = 51;
    expect(matchesAttachedNetworkPlan(drift, plan, 'pivot-a')).toBe(false);
    options[1].derived_from = null;
    expect(matchesAttachedNetworkPlan(attached, plan, 'pivot-a')).toBe(false);
  });
  it.each([
    { ...plan, status: 'fail' }, { ...plan, selected_machines: [], selected_pivots: [] },
    { ...plan, selected_pivots: [{ field_id: 'pivot-b' }] },
    { ...plan, content_digest: 'bad' }, { ...plan, reservoir_balance: {} },
  ])('refuses unsuitable calculator evidence', result => {
    expect(attachNetworkPlan(fixture().input, result, 'pivot-a')).toBeNull();
  });
  it('does not overwrite a derived plan or carry another field', () => {
    const attached = attachNetworkPlan(fixture().input, plan, 'pivot-a');
    expect(attachNetworkPlan(attached, plan, 'pivot-a')).toBeNull();
    expect(attachNetworkPlan(fixture().input, plan, 'pivot-b')).toBeNull();
  });
});

describe('W3 incremental savings', () => {
  function sample() {
    const { input, data } = fixture();
    const details = { basis: 'baseline_minus_option_costs_end_of_year', scope: 'manual_scope_unverified',
      npv: 100, irr_fraction: 0.12, irr_status: 'unique', sustained_simple_payback_year: 2 };
    const report = { ...data.lifecycle_scenario, evaluation_digest: 'c'.repeat(64),
      options: data.lifecycle_scenario.options.map(row => ({ ...row, energy_scope_comparison: details.scope,
        incremental_finance: row.source === 'solar' ? details : null })) };
    return { input, report, details, read: () => readLifecycleEvidence({ ...data, lifecycle_scenario: report }, 50, input) };
  }
  it('retains the evaluation ID and engine values', () => {
    const { read } = sample();
    expect(read()?.evaluationDigest).toBe('c'.repeat(64));
    expect(read()?.options[2].finance).toEqual({npv:100,irrFraction:0.12,paybackYear:2});
  });
  it.each([{npv:NaN}, {irr_fraction:Infinity}, {irr_status:'nonconventional_cash_flows'},
    {sustained_simple_payback_year:11}, {scope:'different_or_mixed_scope'}, {basis:'gross_income'}])(
    'rejects malformed or inapplicable evidence %j', change => {
      const { details, read } = sample();
      Object.assign(details, change);
      expect(read()).toBeNull();
    });
  it('withholds metrics for unequal water or a missing evaluation ID', () => {
    const { report, read } = sample();
    report.options[2].comparable_water_service = false;
    expect(read()).toBeNull();
    report.options[2].comparable_water_service = true;
    report.evaluation_digest = '';
    expect(read()).toBeNull();
  });
});

it('accepts omitted or null specifications without accepting a changed revision', () => {
  const {input, data} = fixture();
  const option = data.lifecycle_scenario.options[0];
  Object.assign(option.assumptions.boq[0], { specification: null });
  expect(readLifecycleEvidence(data,50,input)).not.toBeNull();
  const spec = { reference: 'pump', revision: 'A', document_digest: 'd'.repeat(64) };
  for (const line of [option.assumptions.boq[0],input.options[0].boq[0],option.boq_lines[0]]) {
    Object.assign(line,{specification:{...spec}});
  }
  expect(readLifecycleEvidence(data,50,input)).not.toBeNull();
  Object.assign(option.boq_lines[0],{specification:{...spec, revision:'B'}});
  expect(readLifecycleEvidence(data,50,input)).toBeNull();
});
