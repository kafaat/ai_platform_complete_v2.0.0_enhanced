import { describe, expect, it } from 'vitest';
import {
  budgetStatusLabel,
  economicIntensities,
  seasonBreakEvenInputs,
  type EconomicStateResponse,
  formatMoney,
  formatPercent,
  mixedCurrencies,
  rankCostBreakdown,
  summarizeProfitability,
  topVariances,
  type EconomicStateBody,
  type ProfitabilityResponse,
  type VarianceLine,
} from './fieldProfitability';

describe('summarizeProfitability — honest states', () => {
  it('reports feature-disabled honestly (no fabricated zero)', () => {
    const v = summarizeProfitability({ season_id: 's1', profitability: null, disabled: true });
    expect(v.available).toBe(false);
    expect(v.reason).toContain('غير مفعّل');
    expect(v.revenue).toBeNull();
    expect(v.grossMargin).toBeNull();
    expect(v.profitable).toBeNull();
  });

  it('reports empty ledger with the server note, not a zero profit', () => {
    const v = summarizeProfitability({ season_id: 's1', profitability: null, note_ar: 'القاعدة غير مفعلة' });
    expect(v.available).toBe(false);
    expect(v.reason).toBe('القاعدة غير مفعلة');
    expect(v.totalCost).toBeNull();
  });

  it('surfaces real numbers and flags a profitable season', () => {
    const resp: ProfitabilityResponse = {
      season_id: 's1',
      profitability: {
        season_id: 's1',
        revenue: 100000,
        total_cost: 60000,
        gross_margin: 40000,
        margin_percent: 40,
        yield_quantity: 12.5,
        unit: 't',
        cost_per_unit: 4800,
        revenue_per_unit: 8000,
        currency: 'YER',
      },
    };
    const v = summarizeProfitability(resp);
    expect(v.available).toBe(true);
    expect(v.grossMargin).toBe(40000);
    expect(v.marginPercent).toBe(40);
    expect(v.profitable).toBe(true);
  });

  it('gives no verdict while the farm book holds money that is not in the margin', () => {
    const resp: ProfitabilityResponse = {
      season_id: 's1',
      profitability: {
        season_id: 's1', revenue: 0, total_cost: 60000, gross_margin: -60000, margin_percent: null,
        yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'YER',
      },
      farm_book: {
        excluded: [{ currency: 'YER', entry_type: 'income', category: 'subsidy', amount: '90000.00' }],
      },
    };
    const v = summarizeProfitability(resp);
    expect(v.profitable).toBeNull();
    expect(v.incomplete).toBe(true);
    expect(v.grossMargin).toBe(-60000); // the ledger's own figure, unchanged
    // سداد دين لبيع محسوب ليس دخلاً جديداً.
    const paid = [{ currency: 'YER', entry_type: 'payment', category: 'debt_payment', amount: '10.00' }];
    for (const excluded of [[], paid]) {
      expect(summarizeProfitability({ ...resp, farm_book: { excluded } }).profitable).toBe(false);
    }
  });

  it('flags a loss-making season (negative margin)', () => {
    const v = summarizeProfitability({
      season_id: 's1',
      profitability: {
        season_id: 's1', revenue: 20000, total_cost: 50000, gross_margin: -30000,
        margin_percent: -150, yield_quantity: null, unit: null, cost_per_unit: null,
        revenue_per_unit: null, currency: 'YER',
      },
    });
    expect(v.profitable).toBe(false);
    expect(v.grossMargin).toBe(-30000);
    // الغلّة غير معروفة ⇒ تبقى null لا صفر
    expect(v.costPerUnit).toBeNull();
  });

  it('is honest for null/undefined input', () => {
    expect(summarizeProfitability(null).available).toBe(false);
    expect(summarizeProfitability(undefined).revenue).toBeNull();
  });
});

describe('rankCostBreakdown', () => {
  it('sorts categories by amount desc and drops zero/negative', () => {
    const slices = rankCostBreakdown({ labor: 3000, water: 500, seed: 0, overhead: -10, fertilizer: 1200 });
    expect(slices.map((s) => s.category)).toEqual(['labor', 'fertilizer', 'water']);
    expect(slices[0].amount).toBe(3000);
  });
  it('returns [] for missing breakdown', () => {
    expect(rankCostBreakdown(null)).toEqual([]);
    expect(rankCostBreakdown(undefined)).toEqual([]);
  });
});

describe('topVariances', () => {
  it('ranks by absolute variance amount (biggest impact first)', () => {
    const lines: VarianceLine[] = [
      { season_id: 's', category: 'water', stage: 'x', planned_cost: 100, actual_cost: 120, variance_amount: 20, variance_percent: 20, severity: 'info', explanation: '' },
      { season_id: 's', category: 'labor', stage: 'x', planned_cost: 100, actual_cost: 40, variance_amount: -60, variance_percent: -60, severity: 'warn', explanation: '' },
      { season_id: 's', category: 'seed', stage: 'x', planned_cost: 100, actual_cost: 105, variance_amount: 5, variance_percent: 5, severity: 'info', explanation: '' },
    ];
    expect(topVariances(lines, 2).map((v) => v.category)).toEqual(['labor', 'water']);
  });
  it('returns [] for non-array', () => {
    expect(topVariances(null)).toEqual([]);
  });
});

describe('economicIntensities — real unit intensities only', () => {
  const base: EconomicStateBody = {
    season_id: 's1', status: 'computed', total_cost: 60000, direct_cost: 50000, indirect_cost: 10000,
    revenue: null, gross_margin: null, cost_per_ha: 4800, water_m3_per_ha: 5200.4,
    water_cost_per_m3: 12.5, energy_kwh_per_m3: 0.42, budget_variance_status: 'watch',
    profitability_status: null, recommendations: [],
  };
  it('extracts present intensities with honest formatting', () => {
    const rows = economicIntensities(base);
    expect(rows.map((r) => r.label)).toEqual(['تكلفة/هـ', 'ماء م³/هـ', 'تكلفة الماء/م³', 'طاقة كو.س/م³']);
    expect(rows[1].value).toBe('5200');
    expect(rows[3].value).toBe('0.42');
  });
  it('keeps a measured zero water intensity distinct from missing data', () => {
    // Copilot على #1001: كان `> 0` يُسقِط الصفر المقيس فيبدو كغياب قياس.
    const rows = economicIntensities({ ...base, water_m3_per_ha: 0 });
    expect(rows.find((r) => r.label === 'ماء م³/هـ')?.value).toBe('0');
  });
  it('drops null intensities instead of zeroing them', () => {
    const rows = economicIntensities({ ...base, cost_per_ha: null, water_m3_per_ha: null, water_cost_per_m3: null, energy_kwh_per_m3: null });
    expect(rows).toEqual([]);
    expect(economicIntensities(null)).toEqual([]);
  });
  it('maps budget status to Arabic honestly (unknown passes through)', () => {
    expect(budgetStatusLabel('critical')).toBe('انحراف حرج');
    expect(budgetStatusLabel('not_available')).toBe('لا موازنة بعد');
    expect(budgetStatusLabel('weird')).toBe('weird');
    expect(budgetStatusLabel(null)).toBe('—');
  });
});

describe('formatters — never fabricate a zero for missing data', () => {
  it('formatMoney renders — for null and a localized number otherwise', () => {
    expect(formatMoney(null)).toBe('—');
    expect(formatMoney(undefined, 'YER')).toBe('—');
    expect(formatMoney(1234567, 'YER')).toBe('1,234,567 YER');
    expect(formatMoney(0, 'YER')).toBe('0 YER'); // صفر حقيقيّ يُعرَض، null لا
  });
  it('formatPercent renders — for null and one decimal otherwise', () => {
    expect(formatPercent(null)).toBe('—');
    expect(formatPercent(42.37)).toBe('42.4٪');
  });
});

describe('mixedCurrencies — one report, one currency (business-2)', () => {
  const err = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

  it('reads the currencies of a 409 mixed_currency refusal', () => {
    expect(mixedCurrencies(err(409, { code: 'mixed_currency', currencies: ['USD', 'YER'] }))).toEqual(['USD', 'YER']);
  });

  it('ignores other errors (they stay errors)', () => {
    expect(mixedCurrencies(err(409, { code: 'conflict', currencies: ['USD'] }))).toBeNull();
    expect(mixedCurrencies(err(503, { code: 'mixed_currency', currencies: ['USD', 'YER'] }))).toBeNull();
    expect(mixedCurrencies(err(409, { code: 'mixed_currency', currencies: [] }))).toBeNull();
    expect(mixedCurrencies(new Error('network'))).toBeNull();
  });

  it('asks for a currency instead of showing a sum or a generic error', () => {
    const v = summarizeProfitability({ season_id: 's1', profitability: null, mixed_currency: ['USD', 'YER'] });
    expect(v.available).toBe(false);
    expect(v.reason).toContain('USD، YER');
    expect(v.totalCost).toBeNull();
  });
});

describe('seasonBreakEvenInputs — owner evidence only', () => {
  const base: EconomicStateResponse = {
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
  it('uses the owner area and cost in the owner currency even without revenue', () => {
    expect(seasonBreakEvenInputs(base, 'USD')).toEqual({ areaHa: 50, totalCost: 100, currency: 'USD' });
  });
  it('refuses missing or partial cost coverage in either currency scope', () => {
    expect(seasonBreakEvenInputs(null, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, cost_coverage: undefined }, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, cost_coverage: 'partial', unpriced_operations: 1 }, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, unpriced_in_other_currencies: [{}] }, 'USD')).toBeNull();
  });
  it('does not use a subtotal when book expenses are excluded', () => {
    const expense = { entry_type: 'expense', category: 'fuel', amount: '10', currency: 'USD' };
    expect(seasonBreakEvenInputs({ ...base, farm_book: { excluded: [expense] } }, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, farm_book: { excluded: [{ ...expense, entry_type: 'payment' }] } }, 'USD')).not.toBeNull();
  });
  it('fails closed without owner area or matching currency and season', () => {
    expect(seasonBreakEvenInputs({ ...base, area_evidence: { source: null, area_ha: null } }, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs(base, 'YER')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, currency: null }, null)).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, economic_state: { ...base.economic_state!, season_id: 's2' } }, 'USD')).toBeNull();
  });
  it('honors withheld cost intensity and rejects nonfinite costs', () => {
    expect(seasonBreakEvenInputs({ ...base, economic_state: { ...base.economic_state!, cost_per_ha: null } }, 'USD')).toBeNull();
    expect(seasonBreakEvenInputs({ ...base, economic_state: { ...base.economic_state!, total_cost: Infinity } }, 'USD')).toBeNull();
  });
});
