import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatbotPage } from './ChatbotPage';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('../services/api', () => ({ kongApi: api }));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => ({ fieldId: 'field-A' }) }));
vi.mock('../hooks/useAuth', () => ({
  useAuthSessionQueryIdentity: () => ['A', 17, 'viewer', 1],
  useAuthStore: Object.assign(() => 'viewer', { subscribe: () => () => {} }),
}));
vi.mock('../components/maphub/SoilSamplingPlannerPanel', () => ({ SoilSamplingPlannerPanel: () => null }));

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  vi.clearAllMocks();
  api.get.mockResolvedValue({ data: {} });
});

function sendQuestion(text = 'سؤال') {
  const input = screen.getByRole('textbox');
  fireEvent.change(input, { target: { value: text } });
  fireEvent.submit(input.closest('form')!);
}

describe('field reclamation alongside a validated answer', () => {
  const identity = { field_id: 'field-A', tenant_id: 'A' };
  const receipt = {
    ...identity, status: 'verified', schema_version: 'sahool.structured_advisory.v1',
    answer_ar: 'جواب موثق', creates_decision: false, executes_action: false,
    candidate_previews: [], claims: [{ path: 'soil' }],
  };
  const audit = { persisted: true, status: 'recorded', advisory_validation: receipt };
  const block = {
    ...identity, source: 'soil-service', evidence_digest: 'a'.repeat(64),
    execution_authorized: false, local_compliance_evaluated: false,
    input_quality: 'caller_supplied_unverified', blocked_actions: ['gypsum_rate', 'reclamation_execution'],
    gypsum: { input_basis: 'operator_supplied', status: 'estimated', gypsum_t_per_ha: 2.45 },
    land_capability: {
      input_basis: 'synthetic', status: 'estimated', capability_class: 'III',
      standard: 'USDA-AH210-INDICATIVE@v1', calibrated_for_region: false, missing_factors: [],
      factor_sources: { slope_pct: 'PRIVATE SOURCE' },
    },
  };
  function answer(overrides = {}) {
    const data = {
      ...identity, answer_ar: receipt.answer_ar, generation_status: 'validated_structured_facts',
      mode: 'validated_field_facts', audit_event: audit, advisory_validation: receipt,
      evidence_ids: ['soil-service:reclamation:' + block.evidence_digest],
      reclamation_evidence: block, ...overrides,
    };
    const post = api.post.mockResolvedValue({ data });
    render(<ChatbotPage />);
    sendQuestion();
    return post;
  }
  it('keeps the approved text separate and never sends the planning annotation with a follow-up', async () => {
    // Drive the real typewriter through its final tick independently of CI load.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      answer();
      const note = await screen.findByTestId('ai-reclamation-note');
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(screen.getByText(receipt.answer_ar)).toBeInTheDocument();
      expect(note).toHaveTextContent('2.45 طن/هكتار');
      expect(note).toHaveTextContent('III');
      expect(note).toHaveTextContent('افتراضية');
      expect(note).toHaveTextContent('لا تجيز التنفيذ');
      expect(note).not.toHaveTextContent('PRIVATE SOURCE');
      expect(note.querySelector('button, a')).toBeNull();
      sendQuestion('متابعة');
      expect(api.post.mock.calls[1][1]).toEqual({ question: 'متابعة', field_id: 'field-A', language: 'ar', final_k: 5 });
      await waitFor(() => expect(screen.getAllByTestId('ai-reclamation-note')).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
  });
  it('reports absent measurements without inventing a rate or a class', async () => {
    answer({ reclamation_evidence: {
      ...block, gypsum: { ...block.gypsum, status: 'not_evaluated', gypsum_t_per_ha: null },
      land_capability: { ...block.land_capability, status: 'incomplete', capability_class: null, missing_factors: ['esp_pct'] },
    } });
    const note = await screen.findByTestId('ai-reclamation-note');
    expect(note).toHaveTextContent('تعذّر تقدير الجبس');
    expect(note).toHaveTextContent('تصنيف الأرض غير مكتمل');
    expect(note).not.toHaveTextContent('طن/هكتار');
  });
  it.each([
    { generation_status: 'blocked_by_policy' },
    { field_id: 'other' },
    { evidence_ids: ['soil-service:reclamation:' + 'b'.repeat(64)] },
    { audit_event: { ...audit, persisted: false } },
    { audit_event: { ...audit, advisory_validation: { ...receipt, answer_ar: 'other' } } },
    { reclamation_evidence: { ...block, tenant_id: 'other' } },
    { reclamation_evidence: { ...block, field_id: 'other' } },
    { reclamation_evidence: { ...block, execution_authorized: true } },
    { reclamation_evidence: { ...block, blocked_actions: ['reclamation_execution'] } },
    { reclamation_evidence: { ...block, gypsum: { ...block.gypsum, gypsum_t_per_ha: true } } },
    { reclamation_evidence: { ...block, land_capability: { ...block.land_capability, capability_class: 'invalid' } } },
  ])('withholds mismatched, unsafe or duplicate annotations (%#)', async overrides => {
    answer(overrides);
    await screen.findByTestId('ai-answer-field');
    expect(screen.queryByTestId('ai-reclamation-note')).not.toBeInTheDocument();
  });
});
