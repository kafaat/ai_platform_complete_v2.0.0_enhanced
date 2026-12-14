// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import DecisionEvidencePanel from './DecisionEvidencePanel';
import { useDecisionAgronomicEvidence } from '../../hooks/useApi';
import type { DecisionAgronomicEvidence } from '../../lib/approvalsConsole';

vi.mock('../../hooks/useApi', () => ({ useDecisionAgronomicEvidence: vi.fn() }));
afterEach(() => { cleanup(); vi.clearAllMocks(); });

const cutoff = '2026-11-01T00:00:00Z';
const prior = '2026-10-31T00:00:00Z';
const hash = 'a'.repeat(64);

function fixture(): DecisionAgronomicEvidence {
  return {
    authoritative: true, persisted: true, read_only: true,
    decision_id: 'farm180-decision-a', evidence_complete: true,
    decision: {
      decision_id: 'farm180-decision-a', field_id: 'pivot-a', season_id: 'wheat-2026',
      crop_id: 'wheat', cultivar_id: 'synthetic-cultivar', context_contract_version: 'v1',
      agronomic_context_snapshot_id: 'ctx-a', field_historical_context_snapshot_id: 'hist-a',
      feature_manifest_id: 'manifest-a', feature_manifest_hash: hash, vegetation_snapshot_id: 'veg-a',
    },
    context_snapshot: { snapshot_id: 'ctx-a', as_of_time: cutoff, context: { soil: {} }, content_hash: 'b'.repeat(64), composer_version: 'v1', schema_version: 'v1' },
    historical_snapshot: { historical_snapshot_id: 'hist-a', history_from: '2025-11-01T00:00:00Z', history_to: cutoff, as_of_time: cutoff, history: {}, content_hash: 'c'.repeat(64) },
    feature_manifest: {
      feature_manifest_id: 'manifest-a', as_of_time: cutoff, decision_cutoff_time: cutoff,
      content_hash: hash, hash_matches_decision: true,
      entries: [{ name: 'synthetic-ec', value: 1, unit: 'dS/m', source_service: 'soil-service',
        source_snapshot_id: 'soil-sample-a', formula_version: 'formula-v2',
        observed_at: prior, available_at: prior, quality_status: 'verified' }],
    },
    vegetation_snapshot: { snapshot_id: 'veg-a', contract_version: 'v1', snapshot_hash: 'd'.repeat(64), acquisition_at: prior, data_available_at: prior, quality_gate: {} },
  };
}

function show(data: unknown) {
  vi.mocked(useDecisionAgronomicEvidence).mockReturnValue(
    { data, isLoading: false, isError: false } as ReturnType<typeof useDecisionAgronomicEvidence>,
  );
  return render(<DecisionEvidencePanel decisionId="farm180-decision-a" />);
}

it('exposes persisted scope, references and full provenance instead of inferring them', () => {
  const { container } = show(fixture());
  for (const value of ['farm180-decision-a', 'pivot-a', 'wheat-2026', 'synthetic-cultivar',
    'ctx-a', 'hist-a', 'manifest-a', 'veg-a', 'soil-sample-a', 'formula-v2', hash]) {
    expect(container.textContent).toContain(value);
  }
  expect(screen.getAllByText(hash)).toHaveLength(2);
});

it('marks missing source metadata and an unavailable pinned snapshot explicitly', () => {
  const ev = fixture();
  ev.feature_manifest!.entries[0].source_snapshot_id = null;
  delete ev.feature_manifest!.entries[0].formula_version;
  ev.context_snapshot = null;
  ev.evidence_complete = false;
  const { container } = show(ev);
  expect(container.textContent).toContain('ctx-a');
  expect(container.textContent).toContain('تعذر استرجاعه');
  expect(container.textContent).toContain('سلسلة ناقصة');
  expect(screen.getAllByText('غير متاح')).toHaveLength(2);
  expect(container.textContent).not.toContain('soil-sample-a');
  expect(container.textContent).not.toContain('formula-v2');
});

it.each(['authoritative', 'persisted', 'read_only', 'decision_id'] as const)('rejects invalid %s before displaying evidence', (key) => {
  const ev = { ...fixture(), [key]: key === 'decision_id' ? 'wrong-decision' : false };
  const { container } = show(ev);
  expect(screen.getByRole('alert').textContent).toContain('الدليل غير متاح');
  expect(container.textContent).not.toContain('soil-sample-a');
});

it('rejects a mismatched nested decision identity', () => {
  const ev = fixture();
  ev.decision.decision_id = 'wrong-decision';
  show(ev);
  expect(screen.getByRole('alert').textContent).toContain('الدليل غير متاح');
});

it.each([
  (ev: DecisionAgronomicEvidence) => { ev.context_snapshot!.snapshot_id = 'wrong-pivot-b'; },
  (ev: DecisionAgronomicEvidence) => { ev.historical_snapshot!.historical_snapshot_id = 'wrong-pivot-b'; },
  (ev: DecisionAgronomicEvidence) => { ev.feature_manifest!.feature_manifest_id = 'wrong-pivot-b'; },
  (ev: DecisionAgronomicEvidence) => { ev.vegetation_snapshot!.snapshot_id = 'wrong-pivot-b'; },
])('fails closed on a substituted linked snapshot', (substitute) => {
  const ev = fixture();
  substitute(ev);
  const { container } = show(ev);
  expect(screen.getByRole('alert').textContent).toContain('مرجع مسترجع لا يطابق المرجع المثبت');
  expect(container.textContent).not.toContain('soil-sample-a');
  expect(container.textContent).not.toContain('سلسلة كاملة');
});

it('preserves legacy and late-feature warnings', () => {
  const ev = fixture();
  ev.feature_manifest!.hash_matches_decision = false;
  ev.feature_manifest!.entries[0].available_at = '2026-11-02T00:00:00Z';
  ev.evidence_complete = false;
  const { container, rerender } = show(ev);
  expect(container.textContent).toContain('تحذير نزاهة');
  expect(container.textContent).toContain('تسريب!');
  const legacy = { ...ev, decision: { decision_id: ev.decision_id, context_contract_version: 'legacy_unbound' },
    context_snapshot: null, historical_snapshot: null, feature_manifest: null, vegetation_snapshot: null };
  vi.mocked(useDecisionAgronomicEvidence).mockReturnValue(
    { data: legacy, isLoading: false, isError: false } as ReturnType<typeof useDecisionAgronomicEvidence>,
  );
  rerender(<DecisionEvidencePanel decisionId="farm180-decision-a" />);
  expect(container.textContent).toContain('legacy_unbound');
  expect(container.textContent).not.toContain('soil-sample-a');
});
