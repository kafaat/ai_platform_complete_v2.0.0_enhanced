// UI contract P1 (lab UI/API audit of main 33e7022c): three read endpoints whose web client
// read a shape the server never sends. Every fixture here is the server's own output, built
// by the Python builders in tests_v9/test_ui_contract_p1_server_fixtures.py (which fails if
// this JSON drifts). Only axios is stubbed; the real fetchers, hooks and panels run.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import server from '../test/fixtures/uiContractP1.server.json';

const { mockGet, mockClient } = vi.hoisted(() => {
  const get = vi.fn();
  return {
    mockGet: get,
    mockClient: {
      get,
      post: vi.fn(),
      put: vi.fn(),
      patch: vi.fn(),
      interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    },
  };
});
vi.mock('axios', () => ({ default: { create: vi.fn(() => mockClient) } }));

import { fetchDecisionExplain } from '../services/api';
import { useDecisionExplain, useDecisionExplainInsight } from '../hooks/useApi';
import DecisionStudioPage from './DecisionStudioPage';
import FieldWorkspaceTimelinePanel from './FieldWorkspaceTimelinePanel';
import { FieldDataCompletenessPanel } from './FieldWorkspaceDataPanels';

function withClient(ui: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  cleanup();
  mockGet.mockReset();
});

describe('P1-1: Decision Studio reads the real /explain response', () => {
  it('normalises the server shape (signals/confidence/constraints are objects) without throwing', async () => {
    mockGet.mockResolvedValueOnce({ data: server.decision_explain });
    const out = await fetchDecisionExplain('dec_contract_1');
    expect(out.source).toBe('explain');
    expect(out.found).toBe(true);
    const ex = out.explanation!;
    expect(ex.confidence).toBe(0.72);
    expect(ex.calibrated).toBe(false);
    expect(ex.signals.find((s) => s.key === 'needs_irrigation')?.value).toBe(true);
    expect(ex.signals.find((s) => s.key === 'data_quality')?.value).toBe('partial');
    expect(ex.signals.some((s) => s.label_ar === 'مائي' && s.status === 'risk')).toBe(true);
    expect(ex.policy?.resolved).toBe('profit_max');
    expect(ex.policy?.applied).toBe('water_saving');
    expect(ex.constraints.find((c) => c.key === 'max_application_mm')?.value).toBe(15);
    expect(ex.constraints.find((c) => c.key === 'season_budget_mm')?.value).toBe(300);
    expect(ex.final.recommended_action).toBe('ريّ 12 مم يوم 2');
  });

  it('the page shows the explanation, not the error state', async () => {
    mockGet.mockResolvedValue({ data: server.decision_explain });
    withClient(<DecisionStudioPage />);
    fireEvent.change(screen.getByPlaceholderText('dec_...'), { target: { value: 'dec_contract_1' } });
    fireEvent.submit(screen.getByPlaceholderText('dec_...').closest('form')!);
    expect(await screen.findByText('القرار النهائيّ')).toBeInTheDocument();
    expect(screen.getByText('ريّ 12 مم يوم 2')).toBeInTheDocument();
    expect(screen.getByText(/الثقة 72%/)).toBeInTheDocument();
    expect(screen.queryByText(/تعذّر جلب شرح القرار/)).not.toBeInTheDocument();
  });
  it('the studio hook and the raw insight hook do not share a cache entry', async () => {
    mockGet.mockResolvedValue({ data: server.decision_explain });
    function Both() {
      const raw = useDecisionExplainInsight('dec_contract_1');
      const studio = useDecisionExplain('dec_contract_1');
      if (!raw.data || !studio.data) return <p>loading</p>;
      const rawSignals = (raw.data.explanation as { signals?: unknown } | null)?.signals;
      return (
        <p>
          {`raw:${Array.isArray(rawSignals) ? 'array' : typeof rawSignals}`}
          {` studio:${Array.isArray(studio.data.explanation?.signals) ? 'array' : 'other'}`}
        </p>
      );
    }
    withClient(<Both />);
    expect(await screen.findByText('raw:object studio:array')).toBeInTheDocument();
  });
});

describe('P1-2: Field Workspace timeline reads timestamp/summary_ar and shows degraded', () => {
  it('shows each event summary and time from the server shape', async () => {
    mockGet.mockResolvedValueOnce({ data: server.field_timeline });
    withClient(<FieldWorkspaceTimelinePanel fieldId="f-1" seasonId="s-1" />);
    expect(await screen.findByText('operation.irrigation.completed (120 م³)')).toBeInTheDocument();
    expect(screen.getByText('lifecycle.transitioned → vegetative')).toBeInTheDocument();
    expect(screen.getByText('2026-10-01T06:30:00+00:00')).toBeInTheDocument();
    expect(screen.getAllByRole('listitem')).toHaveLength(2);
  });

  it('a degraded 200 says so instead of "no saved events"', async () => {
    mockGet.mockResolvedValueOnce({ data: server.field_timeline_degraded });
    withClient(<FieldWorkspaceTimelinePanel fieldId="f-1" seasonId="s-1" />);
    expect(await screen.findByText('خط الحقل الزمني يعمل في وضع متدهور')).toBeInTheDocument();
    expect(screen.getByText(server.field_timeline_degraded.note_ar)).toBeInTheDocument();
    expect(screen.queryByText('لا توجد أحداث محفوظة')).not.toBeInTheDocument();
  });
});

describe('P1-3: data completeness reads score_pct and shows improvements_ar', () => {
  it('shows the score and the improvement guidance', async () => {
    mockGet.mockResolvedValueOnce({ data: server.field_completeness });
    withClient(<FieldDataCompletenessPanel fieldId="f-1" />);
    await waitFor(() => expect(screen.getByText(String(server.field_completeness.score_pct))).toBeInTheDocument());
    for (const item of server.field_completeness.improvements_ar) {
      expect(screen.getByText(item.label_ar)).toBeInTheDocument();
      expect(screen.getByText(item.how_ar)).toBeInTheDocument();
    }
  });
});
