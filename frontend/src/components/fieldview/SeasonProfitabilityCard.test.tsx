import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { EconomicStateResponse, ExcludedBookEntry, LedgerSummaryResponse, ProfitabilityResponse } from '../../lib/fieldProfitability';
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

describe('SeasonProfitabilityCard owner-bound break-even', () => {
  const economics: EconomicStateResponse = {
    season_id: 's1', currency: 'USD', cost_coverage: 'recorded_operations',
    unpriced_operations: 0, incomplete_categories: [], unpriced_in_other_currencies: [],
    farm_book: { excluded: [] }, area_evidence: { source: 'field', area_ha: 50 },
    economic_state: {
      season_id: 's1', status: 'computed', total_cost: 100, direct_cost: 100, indirect_cost: 0,
      revenue: null, gross_margin: null, cost_per_ha: 2, water_m3_per_ha: null,
      water_cost_per_m3: null, energy_kwh_per_m3: null, budget_variance_status: 'normal',
      profitability_status: null, recommendations: [],
    },
  };
  const partialSummary: LedgerSummaryResponse = {
    summary: {
      operation_count: 2, total_cost: 75, direct_cost: 75, indirect_cost: 0, cost_breakdown: { fuel: 75 },
      water_volume_m3: null, energy_kwh: 0, diesel_liters: 0, equipment_hours: 0, labor_hours: 0,
      syncable_cost: 0, control_only: true,
    },
  };
  function renderEconomics(economicState: EconomicStateResponse | null) {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <SeasonProfitabilityCard hasSeason summary={partialSummary} economicState={economicState} currency="USD" areaHa={80} />
      </QueryClientProvider>,
    );
  }
  it('does not offer a break-even calculation on a raw subtotal when the owner response is absent', () => {
    renderEconomics(null);
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
    expect(screen.getByTestId('break-even-unavailable')).toBeTruthy();
  });
  it('does not offer the calculation when another currency contains unpriced work', () => {
    renderEconomics({ ...economics, unpriced_in_other_currencies: [{}] });
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
  });
  it('owner-currency-intensity: uses the economic owner USD before profitability exists', () => {
    renderEconomics({ ...economics, economic_state: { ...economics.economic_state!, water_cost_per_m3: 7 } });
    const text = screen.getByTestId('economic-intensities').textContent ?? '';
    expect(text).toContain('2 USD');
    expect(text).toContain('7 USD');
    expect(text).not.toContain('YER');
  });
  it('owner-currency-intensity: withholds monetary intensity without owner currency but keeps physical water', () => {
    renderEconomics({ ...economics, currency: undefined, economic_state: { ...economics.economic_state!, water_m3_per_ha: 150, water_cost_per_m3: 7 } });
    const text = screen.getByTestId('economic-intensities').textContent ?? '';
    expect(text).toContain('150');
    expect(text).not.toContain('تكلفة/هـ');
    expect(text).not.toContain('تكلفة الماء/م³');
  });
  it('owner-currency-intensity: withholds monetary intensity when selection and owner differ', () => {
    renderEconomics({ ...economics, currency: 'EUR', economic_state: { ...economics.economic_state!, water_m3_per_ha: 150, water_cost_per_m3: 7 } });
    const text = screen.getByTestId('economic-intensities').textContent ?? '';
    expect(text).toContain('150');
    expect(text).not.toContain('تكلفة/هـ');
    expect(text).not.toContain('تكلفة الماء/م³');
  });
  it('offers the calculation when the owner supplied complete recorded costs and area', () => {
    renderEconomics(economics);
    expect(screen.getByTestId('break-even-tool')).toBeTruthy();
    expect(screen.queryByTestId('break-even-unavailable')).toBeNull();
  });
});
