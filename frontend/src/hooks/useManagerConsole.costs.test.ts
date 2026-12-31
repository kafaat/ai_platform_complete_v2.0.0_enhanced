import { renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useCostsByField } from './useManagerConsole';

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  useQuery: vi.fn(),
}));
vi.mock('@tanstack/react-query', () => ({ useQuery: mocks.useQuery, useMutation: vi.fn(), useQueryClient: vi.fn() }));
vi.mock('../services/api', () => ({ kongApi: { get: mocks.get }, provisionTenant: vi.fn() }));
vi.mock('./useAuth', () => ({ useAuthStore: vi.fn() }));

function query() {
  const { unmount } = renderHook(useCostsByField, { initialProps: true });
  const queryFn = mocks.useQuery.mock.lastCall![0].queryFn as () => Promise<unknown>;
  unmount();
  return queryFn();
}

describe('costs by field wire contract', () => {
  beforeEach(() => vi.clearAllMocks());

  it('distinguishes an actual empty list from a recorded zero amount', async () => {
    mocks.get.mockResolvedValueOnce({ data: [] });
    await expect(query()).resolves.toEqual([]);
    mocks.get.mockResolvedValueOnce({ data: [{ field_id: 'a', total_usd: 0 }] });
    await expect(query()).resolves.toEqual([{ field_id: 'a', total_usd: 0 }]);
    expect(mocks.get).toHaveBeenCalledWith('/api/v1/analytics/costs/by-field');
  });

  const invalidPayloads: unknown[] = [
    {}, null, '[]', { disabled: true }, [null], [{}], [{ field_id: '', total_usd: 1 }],
    [{ field_id: 'a', total_usd: '25' }], [{ field_id: 'a', total_usd: NaN }],
    [{ field_id: 'a', total_usd: Infinity }], [{ field_id: 'a', total_usd: 1 }, { field_id: 'a', total_usd: 2 }],
    [{ field_id: 'a', total_usd: Number.MAX_VALUE }, { field_id: 'b', total_usd: Number.MAX_VALUE }],
  ];
  it.each(invalidPayloads.map((payload, i) => ({ payload, i })))('rejects malformed success payload $i', async ({ payload }) => {
    mocks.get.mockResolvedValueOnce({ data: payload });
    await expect(query()).rejects.toThrow('invalid_costs_by_field_response');
  });

  it('keeps 404 disabled separate from other HTTP failures', async () => {
    mocks.get.mockRejectedValueOnce({ response: { status: 404 } });
    await expect(query()).resolves.toEqual({ disabled: true });
    const unavailable = { response: { status: 503 } };
    mocks.get.mockRejectedValueOnce(unavailable);
    await expect(query()).rejects.toEqual(unavailable);
  });
});
