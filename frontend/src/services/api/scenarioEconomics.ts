import { typedNumber } from '../../lib/typedNumber';
import { kongApi } from './client';

export const economicInputs = {
  expected_yield_t_ha: 'الإنتاج المتوقع',
  crop_price_per_t: 'سعر المحصول',
  irrigation_m3_ha: 'ماء الري (م³/هـ)',
  water_price_per_m3: 'سعر المتر المكعب',
  energy_kwh_ha: 'الطاقة (ك.و.س/هـ)',
  energy_price_per_kwh: 'سعر الكيلوواط ساعة',
  fertilizer_kg_ha: 'السماد (كغ/هـ)',
  fertilizer_price_per_kg: 'سعر كيلوغرام السماد',
};
export type InputKey = keyof typeof economicInputs;
export type EconomicDraft = Partial<Record<InputKey, string>>;
export type YieldUnit = 't' | 'kg';
export const inputKeys = Object.keys(economicInputs) as InputKey[];

export function buildEconomics(rows: EconomicDraft[], currency: string, unit: YieldUnit) {
  const code = currency.trim().toUpperCase();
  if (!/^[A-Z]{3,12}$/.test(code)) throw new Error('أدخل رمز العملة بالحروف اللاتينية.');
  if (unit !== 't' && unit !== 'kg') throw new Error('اختر وحدة الإنتاج.');
  function convert(row: EconomicDraft) {
    const values = {} as Record<InputKey, number | null>;
    for (const key of inputKeys) {
      const value = typedNumber(economicInputs[key], row[key] ?? '');
      const factor = unit === 'kg' ? (key === 'expected_yield_t_ha' ? 0.001 : key === 'crop_price_per_t' ? 1000 : 1) : 1;
      if (value != null && (value < 0 || !Number.isFinite(value * factor))) {
        throw new Error(`راجع قيمة ${economicInputs[key]}، يلزم رقم غير سالب.`);
      }
      values[key] = value === null ? null : value * factor;
    }
    return values;
  }
  return {
    currency: code, baseline: convert(rows[0]),
    alternatives: rows.slice(1).map((r, i) => ({ scenario_id: `alternative-${i+1}`, ...convert(r) })),
  };
}

interface Assessment {
  status: 'evaluated' | 'not_evaluated';
  state: Record<'gross_revenue' | 'water_cost' | 'energy_cost' | 'fertilizer_cost' |
    'total_cost' | 'expected_margin', number | null> | null;
  roi_pct: number | null;
  limitations: string[];
}
export interface Comparison {
  schema_version: 'economic_scenario_comparison.v2';
  currency: string;
  baseline: Assessment;
  alternatives: (Assessment & {
    scenario_id: string; comparable: boolean; margin_delta: number | null;
  })[];
  best_comparable_scenario_id: string | null;
}

export async function compareEconomics(input: ReturnType<typeof buildEconomics>, signal: AbortSignal) {
  const { data } = await kongApi.post<Comparison>('/api/v1/scenario/economics', input, { signal });
  const requested = [input.baseline, ...input.alternatives];
  if (data.schema_version !== 'economic_scenario_comparison.v2' || data.currency !== input.currency ||
      data.alternatives.length !== input.alternatives.length ||
      data.alternatives.some((a, i) => a.scenario_id !== input.alternatives[i].scenario_id) ||
      [data.baseline, ...data.alternatives].some((row, i) =>
        !Array.isArray(row.limitations) || (row.status === 'evaluated'
          ? !row.state || inputKeys.some(k => requested[i][k] == null)
          : row.status !== 'not_evaluated' || row.state != null))) {
    throw new Error('تعذّر مطابقة النتيجة مع المدخلات.');
  }
  return data;
}
