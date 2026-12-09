import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useScopedSimulateWhatIf, type WhatIfInput } from './useGisTemporalOps';

// Exercise the real application hook and React Query; only the HTTP boundary is stubbed.
const api = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock('../services/api', () => ({ kongApi: api }));

const input: WhatIfInput = {
  field_id: 'field-a', crop: 'wheat', lat: 15.05, lon: 45.55,
  soil_type: 'loam', planting_date: '2026-01-01', scenario: 'reduce_irrigation',
};
const response = {
  data: {
    field_id: input.field_id, available: true, season_complete: true,
    baseline_yield_t_ha: 2, action_yield_t_ha: 4, note_ar: 'original response',
  },
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

let client: QueryClient;
function wrapper({ children }: { children: React.ReactNode }) {
  return React.createElement(QueryClientProvider, { client }, children);
}
function mount() {
  return renderHook(({ current }: { current: WhatIfInput | null }) => useScopedSimulateWhatIf(current), {
    initialProps: { current: input as WhatIfInput | null }, wrapper,
  });
}
async function settle(request: ReturnType<typeof deferred<typeof response>>, value = response) {
  await act(async () => { request.resolve(value); await request.promise; });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

beforeEach(() => {
  api.post.mockReset();
  api.get.mockReset();
  client = new QueryClient({ defaultOptions: { mutations: { retry: false, gcTime: 0 } } });
});
afterEach(() => { cleanup(); client.clear(); });

describe('what-if results stay invalidated after leaving their input context', () => {
  it.each([
    ['field', { ...input, field_id: 'field-b' }],
    ['scenario', { ...input, scenario: 'no_irrigation' }],
    ['incomplete input', null],
  ] as const)('does not restore a completed result after a %s round-trip without another run', async (_name, other) => {
    api.post.mockResolvedValue(response);
    const view = mount();
    act(() => view.result.current.run());
    await waitFor(() => expect(view.result.current.data?.note_ar).toBe('original response'));

    view.rerender({ current: other });
    expect(view.result.current.data).toBeUndefined();
    view.rerender({ current: input });
    expect(view.result.current.data).toBeUndefined();
    expect(view.result.current.isPending).toBe(false);
    expect(api.post).toHaveBeenCalledTimes(1);

    // Returning to the same inputs still allows a fresh, explicit run.
    act(() => view.result.current.run());
    await waitFor(() => expect(view.result.current.data?.note_ar).toBe('original response'));
    expect(api.post).toHaveBeenCalledTimes(2);
  });

  it.each([
    ['field', { ...input, field_id: 'field-b' }],
    ['scenario', { ...input, scenario: 'no_irrigation' }],
  ] as const)('ignores a pending reply after a %s round-trip', async (_name, other) => {
    const request = deferred<typeof response>();
    api.post.mockReturnValue(request.promise);
    const view = mount();
    act(() => view.result.current.run());
    view.rerender({ current: other });
    view.rerender({ current: input });
    await settle(request);
    expect(view.result.current.data).toBeUndefined();
    expect(view.result.current.isPending).toBe(false);
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it('keeps the result across equivalent input objects without an extra request', async () => {
    api.post.mockResolvedValue(response);
    const view = mount();
    act(() => view.result.current.run());
    await waitFor(() => expect(view.result.current.data?.note_ar).toBe('original response'));
    view.rerender({ current: { ...input } });
    expect(view.result.current.data?.note_ar).toBe('original response');
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it('keeps a new result when a discarded request completes last', async () => {
    const first = deferred<typeof response>();
    const second = deferred<typeof response>();
    api.post.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const view = mount();
    act(() => view.result.current.run());
    view.rerender({ current: { ...input, scenario: 'no_irrigation' } });
    act(() => view.result.current.run());
    const fresh = { data: { ...response.data, note_ar: 'new response' } };
    await act(async () => { second.resolve(fresh); await second.promise; });
    await waitFor(() => expect(view.result.current.data?.note_ar).toBe('new response'));
    await settle(first);
    expect(view.result.current.data?.note_ar).toBe('new response');
    expect(api.post).toHaveBeenCalledTimes(2);
  });
});
