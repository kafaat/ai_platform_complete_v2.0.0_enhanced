import { describe, expect, it } from 'vitest';
import { financialQueryData } from './fieldProfitability';

const data = { season_id: 'season-a', profitability: { revenue: 100 } };
const ready = { data, isError: false, isRefetchError: false, isPlaceholderData: false };

describe('same-key financial read failures', () => {
  it('retains a successful same-key result on a transient refetch failure', () => {
    expect(financialQueryData({ ...ready, isError: true, isRefetchError: true, error: { response: { status: 503 } } })).toBe(data);
    expect(financialQueryData({ ...ready, isError: true, isRefetchError: true, error: new Error('offline') })).toBe(data);
  });

  it('does not display initial failures, placeholders or authorization/not-found errors', () => {
    expect(financialQueryData({ ...ready, isError: true })).toBeNull();
    expect(financialQueryData({ ...ready, isPlaceholderData: true })).toBeNull();
    for (const status of [400, 401, 403, 404, 409]) {
      expect(financialQueryData({ ...ready, isError: true, isRefetchError: true, error: { response: { status } } })).toBeNull();
    }
  });
});
