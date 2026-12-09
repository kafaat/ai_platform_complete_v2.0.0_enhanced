import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import server from '../test/fixtures/uiContractP1.server.json';

// Valid server shape: absent policy_decision.auto is returned as null, not false.
const fixture = { ...server.decision_explain,
  decision_id: 'review_decision', confidence: 0.9,
  explanation: { ...server.decision_explain.explanation,
    confidence: { value: 0, present: true, data_quality: null },
    signals: { water: { present: true, needs_irrigation: false, depletion_mm: 0, deficit_mm: 0 } },
    policy: { present: true, resolved: null, applied: 'water_saving', auto: null, reasons_ar: [] },
    constraints: { max_application_mm: 0, season_budget_mm: 0, budget_exhausted: false },
  }, outcomes: [], evidence: null,
};

const { get, client } = vi.hoisted(() => {
  const get = vi.fn();
  return { get, client: { get, post: vi.fn(), put: vi.fn(), patch: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } } };
});
vi.mock('axios', () => ({ default: { create: vi.fn(() => client) } }));

import { fetchDecisionExplain } from '../services/api';
import { FieldDataCompletenessPanel, FieldReadinessPanel } from './FieldWorkspaceDataPanels';
import DecisionStudioPage from './DecisionStudioPage';

beforeEach(() => { cleanup(); get.mockReset(); });
function renderCached(key: unknown[], data: unknown, ui: ReactNode) {
  const q = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  q.setQueryData(key, data, { updatedAt: Date.now() - 600_000 });
  return render(<QueryClientProvider client={q}>{ui}</QueryClientProvider>);
}
function error(status: number) { return Object.assign(new Error(`HTTP ${status}`), { response: { status } }); }

describe('independent source/DTO review witnesses', () => {
  it('preserves actual backend zero and false values', async () => {
    get.mockResolvedValueOnce({ data: fixture });
    const out = await fetchDecisionExplain('review_decision');
    expect(out.explanation?.confidence).toBe(0);
    expect(out.explanation?.signals.find(s => s.key === 'needs_irrigation')?.value).toBe(false);
    expect(out.explanation?.signals.find(s => s.key === 'depletion_mm')?.value).toBe(0);
    expect(out.explanation?.constraints.find(c => c.key === 'season_budget_mm')?.value).toBe(0);
    expect(out.explanation?.constraints.find(c => c.key === 'budget_exhausted')?.value).toBe(false);
  });
  it('does not convert backend unknown policy auto into an asserted manual decision', async () => {
    expect(fixture.explanation.policy.auto).toBeNull();
    get.mockResolvedValueOnce({ data: fixture });
    const out = await fetchDecisionExplain('review_decision');
    expect(out.explanation?.policy?.auto).toBeNull();
  });
  it.each([true, false])('preserves explicit policy auto=%s', async (auto) => {
    get.mockResolvedValueOnce({ data: { ...fixture, explanation: { ...fixture.explanation,
      policy: { ...fixture.explanation.policy, auto } } } });
    expect((await fetchDecisionExplain('review_decision')).explanation?.policy?.auto).toBe(auto);
  });
  it('preserves unknown policy selection through the lineage fallback', async () => {
    get.mockRejectedValueOnce(error(404));
    get.mockResolvedValueOnce({ data: { decision_id: 'review_decision', outcomes: [], decision: {
      decision_id: 'review_decision', decision_type: 'crop_twin', confidence: 0,
      decision_value: { policy_decision: { applied_policy: 'water_saving' } },
    } } });
    const out = await fetchDecisionExplain('review_decision');
    expect(out.source).toBe('lineage_derived');
    expect(out.explanation?.policy?.auto).toBeNull();
    expect(out.explanation?.confidence).toBe(0);
  });
  it('labels unknown policy selection without claiming manual or automatic', async () => {
    get.mockResolvedValue({ data: fixture });
    renderCached(['unrelated'], {}, <DecisionStudioPage />);
    fireEvent.change(screen.getByPlaceholderText('dec_...'), { target: { value: 'review_decision' } });
    fireEvent.submit(screen.getByPlaceholderText('dec_...').closest('form')!);
    expect(await screen.findByText('طريقة الاختيار غير مسجّلة')).toBeInTheDocument();
    expect(screen.queryByText('يدويّة')).not.toBeInTheDocument();
    expect(screen.queryByText('تلقائيّة (auto)')).not.toBeInTheDocument();
    expect(screen.queryByText(/بيانات قديمة غير محدَّثة/)).not.toBeInTheDocument();
  });
  it.each([401, 403])('hides cached completeness after HTTP %s', async (status) => {
    get.mockRejectedValue(error(status));
    renderCached(['field-workspace', 'review_field', 'data-completeness'],
      { field_id: 'review_field', score_pct: 85, present: ['private_dimension'], missing: [] },
      <FieldDataCompletenessPanel fieldId="review_field" />);
    expect(await screen.findByText('لا تملك صلاحية عرض هذه البيانات')).toBeInTheDocument();
    expect(screen.queryByText('85')).not.toBeInTheDocument();
    expect(screen.queryByText('private_dimension')).not.toBeInTheDocument();
  });
  it.each([503, undefined])('labels cached completeness stale after %s refresh failure', async (status) => {
    get.mockRejectedValue(status ? error(status) : new Error('network unavailable'));
    renderCached(['field-workspace', 'review_field', 'data-completeness'],
      { field_id: 'review_field', score_pct: 85, present: ['private_dimension'], missing: [] },
      <FieldDataCompletenessPanel fieldId="review_field" />);
    expect(await screen.findByText(status ? 'اكتمال البيانات تعمل في وضع متدهور' : 'تعذّر تحميل اكتمال البيانات')).toBeInTheDocument();
    expect(screen.getByText('85')).toBeInTheDocument();
    expect(screen.queryByText(/بيانات قديمة غير محدَّثة/)).toBeInTheDocument();
  });
  it.each([401, 403])('hides cached readiness after HTTP %s', async (status) => {
    get.mockRejectedValue(error(status));
    renderCached(['field-workspace', 'review_field', 'readiness'],
      { field_id: 'review_field', score: 73, items: [], calibrated: false },
      <FieldReadinessPanel fieldId="review_field" />);
    expect(await screen.findByText('لا تملك صلاحية عرض هذه البيانات')).toBeInTheDocument();
    expect(screen.queryByText('73')).not.toBeInTheDocument();
    expect(screen.queryByText('غير معايرة')).not.toBeInTheDocument();
  });
  it.each([503, undefined])('labels cached readiness stale after %s refresh failure', async (status) => {
    get.mockRejectedValue(status ? error(status) : new Error('network unavailable'));
    renderCached(['field-workspace', 'review_field', 'readiness'],
      { field_id: 'review_field', score: 73, items: [] },
      <FieldReadinessPanel fieldId="review_field" />);
    expect(await screen.findByText(status ? 'جاهزية الحقل تعمل في وضع متدهور' : 'تعذّر تحميل جاهزية الحقل')).toBeInTheDocument();
    expect(screen.getByText('73')).toBeInTheDocument();
    expect(screen.getByText(/بيانات قديمة غير محدَّثة/)).toBeInTheDocument();
  });
  it.each([401, 403])('hides cached decision explanation after HTTP %s', async (status) => {
    get.mockRejectedValue(error(status));
    renderCached(['decision-explain-studio', 'review_decision'], {
      decision_id: 'review_decision', decision_type: 'crop_twin', found: true, source: 'explain',
      explanation: { confidence: 0.5, calibrated: false, signals: [], policy: null, constraints: [],
        final: { recommended_action: 'private_cached_action' }, warnings_ar: [] }, outcomes: [], evidence: null,
    }, <DecisionStudioPage />);
    fireEvent.change(screen.getByPlaceholderText('dec_...'), { target: { value: 'review_decision' } });
    fireEvent.submit(screen.getByPlaceholderText('dec_...').closest('form')!);
    expect(await screen.findByText('تعذّر جلب شرح القرار')).toBeInTheDocument();
    expect(screen.queryByText('private_cached_action')).not.toBeInTheDocument();
  });
  it.each([503, undefined])('labels cached decision stale after %s refresh failure', async (status) => {
    get.mockRejectedValue(status ? error(status) : new Error('network unavailable'));
    renderCached(['decision-explain-studio', 'review_decision'], {
      decision_id: 'review_decision', decision_type: 'crop_twin', found: true, source: 'explain',
      explanation: { confidence: 0.5, calibrated: false, signals: [], policy: null, constraints: [],
        final: { recommended_action: 'private_cached_action' }, warnings_ar: [] }, outcomes: [], evidence: null,
    }, <DecisionStudioPage />);
    fireEvent.change(screen.getByPlaceholderText('dec_...'), { target: { value: 'review_decision' } });
    fireEvent.submit(screen.getByPlaceholderText('dec_...').closest('form')!);
    expect(await screen.findByText('تعذّر جلب شرح القرار')).toBeInTheDocument();
    expect(screen.getByText('private_cached_action')).toBeInTheDocument();
    expect(screen.getByText(/بيانات قديمة غير محدَّثة/)).toBeInTheDocument();
  });
});
