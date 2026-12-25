import { describe, expect, it } from 'vitest';
import { reclamationDrainageSourceLabel, reclamationDrainageSourceStatus } from './SoilP3Evidence';

describe('reclamation drainage owner readback', () => {
  const source = {
    drainage_need_source: 'stored_drainage_assessment',
    drainage_assessment_product_id: 'drainage-a',
    drainage_assessment_snapshot_digest: 'a'.repeat(64),
  };
  const product = (status: unknown, override: Record<string, unknown> = {}) => ({
    provenance: { ...source, ...override, owner_source_readback: { drainage_assessment_source: status } },
  });
  for (const status of ['matched_at_read', 'changed', 'missing', 'unproven']) {
    it('reports ' + status, () => expect(reclamationDrainageSourceStatus(product(status))).toBe(status));
  }
  it('does not infer readback from a stored reference', () => {
    expect(reclamationDrainageSourceStatus({ provenance: source })).toBe('unproven');
  });
  it('refuses missing source identity or invalid digest', () => {
    expect(reclamationDrainageSourceStatus(product('matched_at_read', { drainage_assessment_product_id: '' }))).toBe('unproven');
    expect(reclamationDrainageSourceStatus(product('matched_at_read', { drainage_assessment_snapshot_digest: 'bad' }))).toBe('unproven');
  });
  it('keeps caller assumptions unverified', () => {
    expect(reclamationDrainageSourceStatus(product('matched_at_read', { drainage_need_source: 'caller_asserted' }))).toBe('caller_asserted');
  });
  it('says that a stored drainage assessment has replaced the assumption', () => {
    const asserted = { drainage_need_source: 'caller_asserted' };
    const label = reclamationDrainageSourceLabel(product('changed', asserted));
    expect(label).toMatch(/افتراض غير متحقق منه/);
    expect(label).toMatch(/تقييم صرف محفوظ/);
    for (const status of ['missing', 'unproven', undefined]) {
      expect(reclamationDrainageSourceLabel(product(status, asserted))).not.toMatch(/محفوظ/);
    }
  });
  it('warns when the owner source changed', () => {
    expect(reclamationDrainageSourceLabel(product('changed'))).toMatch(/إعادة التقييم/);
  });
});
