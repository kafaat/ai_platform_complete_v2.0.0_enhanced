import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ManagerConsolePage from './ManagerConsolePage';

const mocks = vi.hoisted(() => ({ costs: vi.fn() }));
vi.mock('../hooks/useAuth', () => ({ useAuthStore: () => ({ user: { role: 'owner' } }) }));
vi.mock('../hooks/useManagerConsole', () => ({
  useCostCategories: () => ({ data: { categories: [] } }),
  useCostsByField: mocks.costs,
  useFeasibility: () => ({}),
}));
afterEach(cleanup);

function show(result: unknown) {
  mocks.costs.mockReturnValue(result);
  render(<ManagerConsolePage />);
}

describe('manager cost panel evidence', () => {
  it('only claims completed-task costs, with USD and no season filter', () => {
    show({ data: [{ field_id: 'a', total_usd: 0 }] });
    expect(screen.getByText('تكلفة المهامّ المكتملة لكلّ حقل (USD)')).toBeTruthy();
    expect(screen.getByText(/دون ترشيح الموسم أو الفترة/)).toBeTruthy();
    expect(screen.getByText('0 USD')).toBeTruthy();
  });

  it('keeps an empty response separate from a real zero', () => {
    show({ data: [] });
    expect(screen.getByText(/لا مهامّ مكتملة تحمل تكلفة/)).toBeTruthy();
    expect(screen.queryByText(/إجماليّ المبالغ المسجّلة/)).toBeNull();
  });

  it('does not present a stale amount as a successful response after an error', () => {
    show({ isError: true, data: [{ field_id: 'a', total_usd: 0 }] });
    expect(screen.getByText('تعذّرت قراءة تكاليف المهامّ.')).toBeTruthy();
    expect(screen.queryByText('0 USD')).toBeNull();
  });

  it('does not present absent data as a zero', () => {
    show({});
    expect(screen.getByText('بيانات التكلفة غير متاحة.')).toBeTruthy();
    expect(screen.queryByText('0 USD')).toBeNull();
  });
});
