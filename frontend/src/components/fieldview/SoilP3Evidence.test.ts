import { describe, expect, it } from 'vitest';
import { scopedP3Evidence, scopedReferenceProfile } from './SoilP3Evidence';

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
