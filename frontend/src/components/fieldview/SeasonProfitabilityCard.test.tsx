import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { ExcludedBookEntry, ProfitabilityResponse } from '../../lib/fieldProfitability';
import SeasonProfitabilityCard from './SeasonProfitabilityCard';

function show(excluded: ExcludedBookEntry[], over: Partial<ProfitabilityResponse> = {}) {
  const profitability: ProfitabilityResponse = {
    season_id: 's1',
    profitability: {
      season_id: 's1', revenue: 0, total_cost: 60000, gross_margin: -60000, margin_percent: null,
      yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'YER',
    },
    farm_book: { excluded },
    ...over,
  };
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason profitability={profitability} />
    </QueryClientProvider>,
  );
}

describe('SeasonProfitabilityCard and the farm book', () => {
  it('calls a season a loss only when the farm book holds nothing for it', () => {
    show([]);
    expect(screen.getByText('خاسر')).toBeTruthy();
    expect(screen.getByText('صافي الهامش')).toBeTruthy();
    expect(screen.queryByTestId('season-income-notes')).toBeNull();
  });

  it('shows the farm book amounts and gives no verdict while they are outside the margin', () => {
    show([
      { currency: 'YER', entry_type: 'income', category: 'subsidy', amount: '90000.00' },
      { currency: 'USD', entry_type: 'expense', category: 'fuel', amount: '5000.00' },
    ]);
    expect(screen.queryByText('خاسر')).toBeNull();
    expect(screen.queryByText('رابح')).toBeNull();
    const note = screen.getByTestId('season-income-notes').textContent ?? '';
    expect(note).toContain('دخل · دعم/منحة · 90000.00 YER');
    expect(note).toContain('مصروف · وقود · 5000.00 USD');
    expect(screen.queryByText('صافي الهامش')).toBeNull();
  });

  it('says why there is no margin and still shows the amounts', () => {
    show([{ currency: 'YER', entry_type: 'expense', category: 'labor', amount: '1000.00' }], {
      profitability: null,
      note_ar: 'سبب من الخادم',
    });
    expect(screen.getByText(/سبب من الخادم/)).toBeTruthy();
    expect(screen.getByTestId('season-income-notes').textContent).toContain('مصروف · عمالة · 1000.00 YER');
  });
});
