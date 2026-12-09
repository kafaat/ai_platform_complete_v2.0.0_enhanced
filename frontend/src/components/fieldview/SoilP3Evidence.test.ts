import { describe, expect, it } from 'vitest';
import { currentP3Evidence, scopedP3Evidence, scopedReclamationEconomics, scopedReferenceProfile, reclamationOwnerSourceStatus, reclamationDrainageCostBasis } from './SoilP3Evidence';

describe('stored P3 evidence scope', () => {
  const assessment = { product_id: 'synthetic-p3', tenant_id: 'a', field_id: 'f' };
  it('returns only a product scoped to the selected tenant and field', () => {
    expect(scopedP3Evidence(assessment, 'a', 'f')).toEqual(assessment);
    expect(scopedP3Evidence(assessment, 'b', 'f')).toBeNull();
    expect(scopedP3Evidence(assessment, 'a', 'g')).toBeNull();
  });
  it('rejects incomplete and malformed responses', () => {
    for (const input of [null, [], {}, { ...assessment, product_id: '' }]) {
      expect(scopedP3Evidence(input, 'a', 'f')).toBeNull();
    }
  });
});

describe('reference-only P3 clause evidence', () => {
  const report = {
    profile_id: 'YE-default', engine_version: 'compliance-engine.v1',
    legally_binding: false, verdict: 'non_compliant',
    standards: { 'USDA-HB60@1954': { adoption: 'reference_only' } },
    results: [{ standard: 'USDA-HB60@1954', clause: 'saline.ECe', status: 'fail',
      evidence: { observed: { value: 6, unit: 'dS/m', source: 'fixture:180ha/b/soil' } } }],
  };
  const profile = {
    local_compliance_evaluated: false, execution_authorized: false,
    input_quality: 'caller_supplied_unverified', report,
  };
  const assessment = { product_id: 'synthetic-p3', tenant_id: 'a', field_id: 'f' };
  const withProfile = (value: unknown) => ({ ...assessment, provenance: { standards_profile: value } });
  it('returns versioned clause evidence from the matching stored assessment only', () => {
    expect(scopedReferenceProfile(withProfile(profile), 'a', 'f')).toEqual({
      report, clauses: report.results,
    });
    expect(scopedReferenceProfile(withProfile(profile), 'b', 'f')).toBeNull();
    expect(scopedReferenceProfile(withProfile(profile), 'a', 'g')).toBeNull();
  });
  it('requires the aggregate verdict to agree with clause evidence', () => {
    const cases: [string[], string, boolean][] = [
      [['fail'], 'compliant', false],
      [['pass', 'not_evaluated'], 'compliant', false],
      [['not_applicable'], 'compliant', false],
      [['pass'], 'non_compliant', false],
      [['fail', 'not_evaluated'], 'non_compliant', true],
      [['pass', 'not_evaluated'], 'incomplete', true],
      [['not_applicable'], 'incomplete', true],
      [['pass', 'not_applicable'], 'compliant', true],
    ];
    for (const [statuses, verdict, accepted] of cases) {
      const candidate = { ...profile, report: { ...report, verdict,
        results: statuses.map((status, index) => ({
          ...report.results[0], clause: 'synthetic.' + index, status,
        })),
      } };
      expect(Boolean(scopedReferenceProfile(withProfile(candidate), 'a', 'f'))).toBe(accepted);
    }
  });
  it('withholds legacy, unverified shape, and contradictory authorization claims', () => {
    expect(scopedReferenceProfile(assessment, 'a', 'f')).toBeNull();
    for (const candidate of [
      null, { report }, { ...profile, execution_authorized: true },
      { ...profile, local_compliance_evaluated: true },
      { ...profile, report: { ...report, legally_binding: true } },
      { ...profile, report: { ...report, standards: {} } },
      { ...profile, report: { ...report, results: [{ standard: 'unknown', clause: 'x', status: 'pass' }] } },
      { ...profile, report: { ...report, results: [{ ...report.results[0], status: 'approved' }] } },
    ]) {
      expect(scopedReferenceProfile(withProfile(candidate), 'a', 'f')).toBeNull();
    }
  });
});

describe('stored reclamation economics', () => {
  const scenario = { capex: 65000, annual_opex: 4000, expected_annual_benefit: 12000,
    npv: -100, risk_adjusted_npv: -88, payback_years: null };
  const product = { product_id: 'synthetic-economics', tenant_id: 'a', field_id: 'pivot-a',
    currency: 'USD', generated_at: '2026-12-01T00:00:00Z', recommended_scenario: null,
    provenance: { not_a_financial_guarantee: true },
    scenarios: ['minimum', 'balanced', 'full'].map(name => ({ ...scenario, name })) };
  it('displays the scoped owner result, including negative NPV and unknown payback', () => {
    expect(scopedReclamationEconomics(product, 'a', 'pivot-a')).toEqual({
      product, scenarios: product.scenarios,
    });
    expect(scopedReclamationEconomics(product, 'b', 'pivot-a')).toBeNull();
    expect(scopedReclamationEconomics(product, 'a', 'pivot-b')).toBeNull();
  });
  it('rejects malformed or contradictory economic evidence instead of inventing costs', () => {
    for (const candidate of [
      { ...product, currency: '' }, { ...product, generated_at: null },
      { ...product, provenance: {} }, { ...product, recommended_scenario: 'unknown' },
      { ...product, scenarios: product.scenarios.slice(0, 2) },
      { ...product, scenarios: [product.scenarios[0], product.scenarios[0], product.scenarios[2]] },
      ...[NaN, Infinity, -1, null, '65000'].map(capex => ({
        ...product, scenarios: [{ ...product.scenarios[0], capex }, ...product.scenarios.slice(1)],
      })),
      { ...product, scenarios: [{ ...product.scenarios[0], payback_years: -1 }, ...product.scenarios.slice(1)] },
    ]) {
      expect(scopedReclamationEconomics(candidate, 'a', 'pivot-a')).toBeNull();
    }
  });
});

describe('owner reclamation economics source readback', () => {
  const source = { product_id: 'p', assessment_content_digest: 'a'.repeat(64),
    execution_authorized: false, local_compliance_evaluated: false };
  for (const key of ['gypsum_quantity_source', 'drainage_quantity_source'] as const) {
    const input = (status: unknown, override: Record<string, unknown> = {}) => ({
      provenance: { [key]: { ...source, ...override }, owner_source_readback: { [key]: status } },
    });
    it('distinguishes actual readback outcomes for ' + key, () => {
      for (const status of ['matched_at_read', 'changed', 'missing', 'unproven'] as const) {
        expect(reclamationOwnerSourceStatus(input(status), key)).toBe(status);
      }
    });
    it('does not claim source match on legacy or invalid evidence for ' + key, () => {
      const other = key === 'gypsum_quantity_source' ? 'drainage_quantity_source' : 'gypsum_quantity_source';
      for (const value of [
        input('approved'), input(['matched_at_read']),
        { provenance: { [key]: source } },
        { provenance: { [key]: source, owner_source_readback: { [other]: 'matched_at_read' } } },
        input('matched_at_read', { assessment_content_digest: undefined }),
        input('matched_at_read', { assessment_content_digest: 'bad' }),
        input('matched_at_read', { execution_authorized: true }),
        input('matched_at_read', { local_compliance_evaluated: true }),
        { provenance: { owner_source_readback: { [key]: 'matched_at_read' } } },
      ]) {
        expect(reclamationOwnerSourceStatus(value, key)).toBe('unproven');
      }
    });
  }
});

describe('stored drainage cost basis in the economics card', () => {
  const manual = { source: 'caller_asserted', input_quality: 'caller_supplied_unverified',
    execution_authorized: false, local_compliance_evaluated: false, drainage_required: false };
  const source = { cost_basis: 'caller_supplied_allowance_per_hectare', product_id: 'dap-a',
    engineering_design: false, requires_field_verification: true, execution_authorized: false,
    local_compliance_evaluated: false, drainage_required: true };
  const unknown = 'أساس تكلفة الصرف غير مثبت؛ لا يُستنتج من التكلفة الصفرية عدم الحاجة للصرف';
  const cases: [Record<string, unknown>, string][] = [
    [{ drainage_cost_basis: manual }, 'عدم احتساب مخصص الصرف افتراض تخطيطي غير متحقق منه، وليس إثباتًا لعدم الحاجة للصرف'],
    [{ drainage_cost_basis: { ...manual, drainage_required: true } }, 'مخصص الصرف مبني على افتراض تخطيطي غير متحقق منه'],
    [{ drainage_quantity_source: source }, 'مخصص تكلفة الصرف مستند إلى تقييم محفوظ وأسعار مقدمة من المستدعي — يتطلب تحققًا ميدانيًا'],
    [{ drainage_quantity_source: { ...source, drainage_required: false } }, 'عدم احتساب مخصص الصرف مستند إلى تقييم محفوظ — يتطلب تحققًا ميدانيًا'],
    [{}, unknown],
    [{ drainage_cost_basis: { ...manual, drainage_required: 'false' } }, unknown],
    [{ drainage_cost_basis: { ...manual, execution_authorized: true } }, unknown],
    [{ drainage_quantity_source: { ...source, requires_field_verification: false } }, unknown],
    [{ drainage_quantity_source: source, drainage_cost_basis: manual }, unknown],
    [{ drainage_quantity_source: null, drainage_cost_basis: manual }, unknown],
    [{ drainage_quantity_source: { ...source, product_id: '' } }, unknown],
    [{ drainage_cost_basis: { ...manual, local_compliance_evaluated: true } }, unknown],
    // Lab 1795-v3 C5/C6/C8: each disclaimer flag and the input quality decide on its own.
    [{ drainage_quantity_source: { ...source, engineering_design: true } }, unknown],
    [{ drainage_quantity_source: { ...source, execution_authorized: true } }, unknown],
    [{ drainage_quantity_source: { ...source, local_compliance_evaluated: true } }, unknown],
    [{ drainage_cost_basis: { ...manual, input_quality: 'lab_verified' } }, unknown],
  ];
  cases.forEach(([provenance, expected], index) => {
    it('reports the historical planning basis without asserting approval: ' + index, () => {
      expect(reclamationDrainageCostBasis({ provenance })).toBe(expected);
    });
  });
});


describe('render-time owner assessment scope', () => {
  const assessment = { product_id: 'dap-a', tenant_id: 'tenant-a', field_id: 'pivot-a' };
  const ready = { data: assessment, isError: false, isFetching: false, isPlaceholderData: false };
  it('accepts current scoped drainage or reclamation evidence', () => {
    expect(currentP3Evidence(ready, 'tenant-a', 'pivot-a')).toEqual(assessment);
  });
  it('withholds cached evidence that does not belong to the current field or tenant', () => {
    expect(currentP3Evidence(ready, 'tenant-b', 'pivot-a')).toBeNull();
    expect(currentP3Evidence(ready, 'tenant-a', 'pivot-b')).toBeNull();
    expect(currentP3Evidence({ ...ready, data: { ...assessment, product_id: '' } }, 'tenant-a', 'pivot-a')).toBeNull();
  });
  it('withholds placeholder, in-flight, erroneous and absent assessment data', () => {
    for (const query of [
      { ...ready, isPlaceholderData: true },
      { ...ready, isFetching: true },
      { ...ready, isError: true },
      { ...ready, data: undefined },
    ]) {
      expect(currentP3Evidence(query, 'tenant-a', 'pivot-a')).toBeNull();
    }
  });
});
