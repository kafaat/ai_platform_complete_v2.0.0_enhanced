// Real card + real useGisTemporalOps hook + real React Query; only the HTTP client is mocked.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import GisTemporalOpsCard from './GisTemporalOpsCard';

const mocks = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock('../../services/api', () => ({ kongApi: { post: mocks.post, get: mocks.get } }));

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

function okResult(fieldId: string, scenario: string, extra: Record<string, unknown> = {}) {
  return {
    data: {
      field_id: fieldId,
      available: true,
      simulated: true,
      calibrated: false,
      model_role: 'screening_only',
      season_complete: true,
      progress_pct: 100,
      scenario,
      baseline_yield_t_ha: scenario === 'no_irrigation' ? 1.11 : 2.22,
      action_yield_t_ha: 3.33,
      water_saved_mm: 40,
      recommended_action_helps: true,
      note_ar: null,
      ...extra,
    },
  };
}

let client: QueryClient;
function card(fieldId: string | null): ReactElement {
  return (
    <QueryClientProvider client={client}>
      <GisTemporalOpsCard fieldId={fieldId} cropLabel="قمح" />
    </QueryClientProvider>
  );
}

function openAndFill(fieldId = 'field-A') {
  const view = render(card(fieldId));
  fireEvent.click(screen.getByRole('button', { name: /محاكاة ماذا-لو/ }));
  fireEvent.change(screen.getByLabelText(/خط العرض/), { target: { value: '15.05' } });
  fireEvent.change(screen.getByLabelText(/خط الطول/), { target: { value: '45.55' } });
  fireEvent.change(screen.getByLabelText(/تاريخ الزراعة/), { target: { value: '2026-01-01' } });
  return view;
}

/** Resolve a deferred response and let React Query finish settling the mutation. */
async function settle<T>(d: { promise: Promise<T>; resolve: (v: T) => void }, value: T) {
  await act(async () => { d.resolve(value); await d.promise; });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

const run = () => fireEvent.click(screen.getByRole('button', { name: 'حاكِ' }));
const resultPill = () => screen.queryByText('خطّ الأساس (بلا إجراء) ط/هـ:');

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  mocks.post.mockReset();
  mocks.get.mockReset();
});

describe('what-if result is bound to the field and inputs that produced it (UI-01)', () => {
  it('hides a result for field A once the user switches to field B', async () => {
    mocks.post.mockResolvedValue(okResult('field-A', 'reduce_irrigation'));
    const view = openAndFill('field-A');
    run();
    await waitFor(() => expect(resultPill()).toBeInTheDocument());
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/simulate/what-if', expect.objectContaining({ field_id: 'field-A' }));

    view.rerender(card('field-B'));
    expect(resultPill()).not.toBeInTheDocument();
    expect(screen.queryByText('الإجراء المقترَح يرفع المحصول >2%')).not.toBeInTheDocument();
  });

  it('hides a "reduce irrigation" result once the scenario becomes "stop irrigation"', async () => {
    mocks.post.mockResolvedValue(okResult('field-A', 'reduce_irrigation'));
    openAndFill('field-A');
    run();
    await waitFor(() => expect(resultPill()).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText(/السيناريو/), { target: { value: 'no_irrigation' } });
    expect(resultPill()).not.toBeInTheDocument();
  });

  it('never shows a late response for field A after switching to field B mid-request', async () => {
    const pending = deferred<ReturnType<typeof okResult>>();
    mocks.post.mockReturnValue(pending.promise);
    const view = openAndFill('field-A');
    run();
    await waitFor(() => expect(screen.getByRole('button', { name: '…' })).toBeInTheDocument());

    view.rerender(card('field-B'));
    await settle(pending, okResult('field-A', 'reduce_irrigation'));
    expect(resultPill()).not.toBeInTheDocument();
    expect(screen.queryByText('الإجراء المقترَح يرفع المحصول >2%')).not.toBeInTheDocument();
  });

  it('never shows a late response for an old scenario after changing it mid-request', async () => {
    const pending = deferred<ReturnType<typeof okResult>>();
    mocks.post.mockReturnValue(pending.promise);
    openAndFill('field-A');
    run();
    fireEvent.change(screen.getByLabelText(/السيناريو/), { target: { value: 'no_irrigation' } });
    // the in-flight request belongs to the old scenario: the new one is not shown as pending
    expect(screen.getByRole('button', { name: 'حاكِ' })).toBeInTheDocument();

    await settle(pending, okResult('field-A', 'reduce_irrigation'));
    expect(resultPill()).not.toBeInTheDocument();
  });

  it('a superseded request that resolves after the current one does not overwrite it', async () => {
    const first = deferred<ReturnType<typeof okResult>>();
    const second = deferred<ReturnType<typeof okResult>>();
    mocks.post.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    openAndFill('field-A');
    run();
    fireEvent.change(screen.getByLabelText(/السيناريو/), { target: { value: 'no_irrigation' } });
    run();

    // the first request is still in flight, so wait for the rendered result rather than an idle client
    await act(async () => { second.resolve(okResult('field-A', 'no_irrigation')); await second.promise; });
    await waitFor(() => expect(screen.getByText('1.11')).toBeInTheDocument());
    await settle(first, okResult('field-A', 'reduce_irrigation'));
    expect(screen.getByText('1.11')).toBeInTheDocument();
    expect(screen.queryByText('2.22')).not.toBeInTheDocument();
  });
});

describe('a successful run shows its own warnings and weather source (UI-02)', () => {
  it('shows note_ar and the weather source on available=true, keeping the screening wording', async () => {
    mocks.post.mockResolvedValue(okResult('field-A', 'reduce_irrigation', {
      note_ar: '3 يوماً من الطقس غير مرصود واستُكمِل بالاستيفاء الخطّيّ — الأرقام تقديريّة جزئيّاً',
      data_source: 'Open-Meteo (مرصود + 3 يوماً مُستكمَلاً بالاستيفاء الخطّيّ)',
      weather_provenance: { source: 'observed+gap_filled', gap_filled_days: 3 },
      weather_gap_filled: true,
    }));
    openAndFill('field-A');
    run();
    await waitFor(() => expect(resultPill()).toBeInTheDocument());
    expect(screen.getByText(/استُكمِل بالاستيفاء الخطّيّ — الأرقام تقديريّة جزئيّاً/)).toBeInTheDocument();
    expect(screen.getByText(/Open-Meteo \(مرصود \+ 3 يوماً/)).toBeInTheDocument();
    expect(screen.getByText(/observed\+gap_filled/)).toBeInTheDocument();
    expect(screen.getByText(/محاكاة فرز بنموذج غير معايَر — ليست تنبّؤاً بالغلّة/)).toBeInTheDocument();
  });

  it('still hides the yield verdict on an incomplete season while showing the warnings', async () => {
    mocks.post.mockResolvedValue(okResult('field-A', 'reduce_irrigation', {
      season_complete: false,
      progress_pct: 40,
      baseline_yield_t_ha: null,
      action_yield_t_ha: null,
      recommended_action_helps: true,
      note_ar: 'مُدخَل غير مُدرَج في جداول المحرّك؛ حُسِبت المحاكاة ببارامترات بديلة',
      data_source: 'Open-Meteo (حقيقي)',
    }));
    openAndFill('field-A');
    run();
    await waitFor(() => expect(screen.getByText(/ببارامترات بديلة/)).toBeInTheDocument());
    expect(screen.getByText(/الموسم لم يكتمل \(40٪\)/)).toBeInTheDocument();
    expect(screen.queryByText('الإجراء المقترَح يرفع المحصول >2%')).not.toBeInTheDocument();
    expect(screen.getByText(/Open-Meteo \(حقيقي\)/)).toBeInTheDocument();
  });
});
