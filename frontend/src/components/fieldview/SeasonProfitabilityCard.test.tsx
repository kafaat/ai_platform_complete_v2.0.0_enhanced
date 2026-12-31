import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { kongApi } from '../../services/api';
import type { EconomicStateResponse, ExcludedBookEntry, LedgerSummaryResponse, ProfitabilityResponse, VarianceResponse } from '../../lib/fieldProfitability';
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

describe('SeasonProfitabilityCard and work without a cost', () => {
  const showLedger = (over: Partial<NonNullable<LedgerSummaryResponse['summary']>>) => render(
    <QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason profitability={null} summary={{
        summary: {
          currency: 'USD', operation_count: 3, total_cost: 100, direct_cost: 100, indirect_cost: 0,
          cost_breakdown: { water: 100, seed: null }, water_volume_m3: null, energy_kwh: null,
          diesel_liters: null, equipment_hours: null, labor_hours: null, syncable_cost: 0, control_only: true,
          cost_coverage: { operations_priced: 1, operations_unpriced: 1, operations_in_other_currencies: 1, complete: false },
          ...over,
        },
      }} />
    </QueryClientProvider>,
  );

  it('says how much work the cost leaves out, in the currency of the ledger', () => {
    const { container } = showLedger({});
    expect(screen.getByTestId('ledger-cost-coverage').textContent)
      .toBe('الكلفة لا تشمل كلَّ العمل: من 3 عمليّة، 1 بلا كلفة مسجَّلة، و1 بعملة أخرى.');
    expect(container.textContent).toContain('100 USD');
    expect(container.textContent).not.toContain('YER');
  });

  it('shows no zero cost while no work has a price', () => {
    const { container } = showLedger({
      currency: null, total_cost: null, direct_cost: null, indirect_cost: null, cost_breakdown: { seed: null },
      cost_coverage: { operations_priced: 0, operations_unpriced: 3, operations_in_other_currencies: 0, complete: false },
    });
    expect(container.textContent).not.toMatch(/\b0 (YER|USD)/);
    expect(container.textContent).not.toContain('بتكلفة');
    expect(screen.getByTestId('ledger-cost-coverage').textContent).toContain('3 بلا كلفة مسجَّلة.');
  });

  it('adds nothing when the cost covers all the work, or an older server does not say', () => {
    showLedger({ cost_coverage: { operations_priced: 3, operations_unpriced: 0, operations_in_other_currencies: 0, complete: true } });
    showLedger({ cost_coverage: undefined });
    expect(screen.queryByTestId('ledger-cost-coverage')).toBeNull();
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
  // The margin shown beside it is in another currency and must lend nothing to the calculation.
  const localSale: ProfitabilityResponse = {
    season_id: 's1',
    profitability: {
      season_id: 's1', revenue: 9000, total_cost: 60, gross_margin: 8940, margin_percent: null,
      yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'YER',
    },
    farm_book: { excluded: [] },
  };
  function renderEconomics(economicState: EconomicStateResponse | null) {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <SeasonProfitabilityCard hasSeason profitability={localSale} summary={partialSummary} economicState={economicState} currency="USD" areaHa={80} />
      </QueryClientProvider>,
    );
  }
  afterEach(() => { vi.restoreAllMocks(); });
  it('does not offer a break-even calculation on a raw subtotal when the owner response is absent', () => {
    renderEconomics(null);
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
    expect(screen.getByTestId('break-even-unavailable').textContent).toContain('لم تصل');
  });
  it('withholds the calculation while the server gives no cost per hectare', () => {
    // e.g. 100 USD beside work priced in YER: the server keeps the subtotal and no ratio.
    renderEconomics({ ...economics, excluded_currencies: ['YER'], economic_state: { ...economics.economic_state!, cost_per_ha: null } });
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
    expect(screen.getByTestId('break-even-unavailable').textContent).toContain('بعملة واحدة');
  });
  it('withholds the calculation when the answer is in another currency than the one shown', () => {
    renderEconomics({ ...economics, currency: 'EUR' });
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
  });
  it('prices a typed yield from the owner cost and area, in the owner currency', async () => {
    const get = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: { supported: true, break_even_price_per_t: 0.5, total_yield_t: 200 } });
    renderEconomics(economics);
    fireEvent.change(screen.getByLabelText(/غلّة متوقَّعة/), { target: { value: '4' } });
    await waitFor(() => expect(screen.getByTestId('break-even-tool').textContent).toContain('سعر التعادل'));
    expect(get.mock.calls.map(([url, config]) => [url, config?.params])).toEqual([
      ['/api/v1/economics/break-even', { area_ha: 50, yield_t_per_ha: 4, total_cost: 100 }],
    ]);
    const price = screen.getByTestId('break-even-tool').textContent ?? '';
    expect(price).toContain('USD');
    expect(price).not.toContain('YER');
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


describe('season variance and ledger currency evidence', () => {
  const variance: VarianceResponse = {
    season_id: 's1', currency: 'USD', cost_coverage: 'recorded_operations',
    variance: [{ season_id: 's1', category: 'water', stage: 'x', planned_cost: 80, actual_cost: 100,
      variance_amount: 20, variance_percent: 25, severity: 'warn', explanation: '' }],
    recommendations: [{ code: 'water', title_ar: 'تنبيه تكلفة', message_ar: 'راجع الماء', severity: 'warn' }],
  };
  function showVariance(data: VarianceResponse, selectedCurrency?: string) {
    return render(<QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason seasonId="s1" variance={data} currency={selectedCurrency} />
    </QueryClientProvider>);
  }
  it('uses the variance owner currency even when no profitability exists', () => {
    const { container } = showVariance(variance);
    expect(container.textContent).toContain('20 USD');
    expect(container.textContent).not.toContain('20 YER');
  });
  it('withholds the amount and recommendation when the variance currency is absent', () => {
    showVariance({ ...variance, currency: undefined });
    expect(screen.queryByText('أبرز انحراف:')).toBeNull();
    expect(screen.queryByText('تنبيه تكلفة:')).toBeNull();
    expect(screen.getByTestId('variance-scope-unavailable')).toBeTruthy();
  });
  it('withholds a differently denominated variance after a currency selection', () => {
    showVariance(variance, 'YER');
    expect(screen.queryByText('أبرز انحراف:')).toBeNull();
    expect(screen.getByTestId('variance-scope-unavailable')).toBeTruthy();
  });
  it('withholds variance from another season and an internally mismatched row', () => {
    const first = showVariance({ ...variance, season_id: 's2', variance: [{ ...variance.variance[0], season_id: 's2' }] });
    expect(screen.queryByText('أبرز انحراف:')).toBeNull();
    first.unmount();
    showVariance({ ...variance, variance: [{ ...variance.variance[0], season_id: 's2' }] });
    expect(screen.queryByText('أبرز انحراف:')).toBeNull();
    expect(screen.getByTestId('variance-scope-unavailable')).toBeTruthy();
  });
  it('shows available ranked variance as partial when the owner has unpriced work', () => {
    showVariance({ ...variance, cost_coverage: 'partial', unpriced_operations: 2 });
    expect(screen.getByTestId('variance-cost-coverage').textContent).toContain('2');
    expect(screen.getByText('أبرز انحراف:')).toBeTruthy();
  });
  it('does not lend the margin currency to an unlabelled ledger subtotal', () => {
    const { container } = render(<QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason seasonId="s1" summary={{ summary: {
        operation_count: 2, total_cost: 75, direct_cost: 75, indirect_cost: 0, cost_breakdown: { fuel: 75 },
        water_volume_m3: null, energy_kwh: null, diesel_liters: null, equipment_hours: null, labor_hours: null,
        syncable_cost: 0, control_only: true,
      } }} />
    </QueryClientProvider>);
    expect(container.textContent).not.toContain('75 YER');
    expect(screen.getByTestId('ledger-currency-unavailable')).toBeTruthy();
  });
});

describe('profitability and economic-state scope', () => {
  const result: ProfitabilityResponse = {
    season_id: 's1', currency: 'USD',
    profitability: { season_id: 's1', revenue: 120, total_cost: 70, gross_margin: 50, margin_percent: 41.7,
      yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'USD' },
  };
  function showResult(
    profitability: ProfitabilityResponse,
    overrides: Partial<React.ComponentProps<typeof SeasonProfitabilityCard>> = {},
  ) {
    return render(<QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason seasonId="s1" profitability={profitability} {...overrides} />
    </QueryClientProvider>);
  }
  it('still displays a valid owner-bound profit and currency', () => {
    showResult(result, { currency: 'USD' });
    expect(screen.getByText('رابح')).toBeTruthy();
    expect(screen.getByText('50 USD')).toBeTruthy();
  });
  it.each([
    ['wrong requested season', { ...result, season_id: 's2', profitability: { ...result.profitability!, season_id: 's2' } }, {}],
    ['inner season mismatch', { ...result, profitability: { ...result.profitability!, season_id: 's2' } }, {}],
    ['missing currency', { ...result, currency: undefined, profitability: { ...result.profitability!, currency: '' } }, {}],
    ['inner/envelope currency mismatch', { ...result, currency: 'YER' }, {}],
    ['selected currency mismatch', result, { currency: 'YER' }],
    ['non-finite margin', { ...result, profitability: { ...result.profitability!, gross_margin: Infinity } }, {}],
    ['non-finite revenue', { ...result, profitability: { ...result.profitability!, revenue: NaN } }, {}],
  ] as const)('does not display profit or loss with %s', (_name, profitability, overrides) => {
    const { container } = showResult(profitability, overrides);
    expect(screen.queryByText('رابح')).toBeNull();
    expect(screen.queryByText('خاسر')).toBeNull();
    expect(container.textContent).not.toContain('50 USD');
    expect(container.textContent).not.toContain('50 YER');
  });
  it.each([{ hasSeason: false }, { loading: true }])('does not show a profit badge outside a current read (%j)', (overrides) => {
    showResult(result, overrides);
    expect(screen.queryByText('رابح')).toBeNull();
  });
  const economicState: EconomicStateResponse = {
    season_id: 's2', currency: 'USD', cost_coverage: 'recorded_operations', unpriced_operations: 0,
    incomplete_categories: [], unpriced_in_other_currencies: [], farm_book: { excluded: [] },
    area_evidence: { source: 'field', area_ha: 50 },
    economic_state: { season_id: 's2', status: 'computed', total_cost: 100, direct_cost: 100, indirect_cost: 0,
      revenue: null, gross_margin: null, cost_per_ha: 2, water_m3_per_ha: 150, water_cost_per_m3: 7,
      energy_kwh_per_m3: null, budget_variance_status: 'normal', profitability_status: null, recommendations: [] },
  };
  it('does not show an internally consistent economic state for another selected season', () => {
    showResult(result, { economicState, currency: 'USD' });
    expect(screen.queryByTestId('economic-intensities')).toBeNull();
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
  });
  it('does not show economic intensities when the internal season is inconsistent', () => {
    showResult(result, { economicState: { ...economicState, season_id: 's1' }, currency: 'USD' });
    expect(screen.queryByTestId('economic-intensities')).toBeNull();
    expect(screen.queryByTestId('break-even-tool')).toBeNull();
  });
});

describe('financial read failure', () => {
  it('shows the last scoped values with a read-failure warning but no current profit verdict', () => {
    const profitability: ProfitabilityResponse = {
      season_id: 's1', profitability: {
        season_id: 's1', revenue: 200, total_cost: 100, gross_margin: 100, margin_percent: 50,
        yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'USD',
      },
    };
    const { container } = render(<QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason seasonId="s1" profitability={profitability} readFailed />
    </QueryClientProvider>);
    expect(screen.getByTestId('season-profitability-read-failed')).toBeTruthy();
    expect(container.textContent).toContain('200 USD');
    expect(container.textContent).not.toContain('رابح');
  });

  it('distinguishes a first-read failure from a successful empty ledger', () => {
    const { container } = render(<QueryClientProvider client={new QueryClient()}>
      <SeasonProfitabilityCard hasSeason seasonId="s1" profitability={null} readFailed />
    </QueryClientProvider>);
    expect(screen.getByTestId('season-profitability-read-failed')).toBeTruthy();
    expect(container.textContent).not.toContain('لا بيانات ربحيّة بعد');
  });
});
