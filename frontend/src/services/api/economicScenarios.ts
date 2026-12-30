import { kongApi } from './client';

export interface Input { [key: string]: number | null }
export interface EconomicComparison {
  baseline: Input;
  alternatives: [Input];
  currency: string;
}

interface Scenario {
  status: 'evaluated' | 'not_evaluated';
  limitations?: string[];
}

interface Comparison extends Scenario {
  schema_version: string;
  currency: string;
  baseline: Scenario;
  alternatives: (Scenario & { comparable: boolean; margin_delta: number | null })[];
}

export class EconomicAccessDenied extends Error {}

// Simulation only. The owner's API does not create budgets or ledger entries.
export async function compareEconomicScenarios(payload: EconomicComparison, expectedAuthScope: string) {
  const { data, status } = await kongApi.post<Comparison>('/api/v1/scenario/economics', payload, {
    expectedAuthScope, validateStatus: s => s === 200 || s === 403,
  });
  if (status === 403) throw new EconomicAccessDenied();
  if (data?.schema_version !== 'economic_scenario_comparison.v2' || data.currency !== payload.currency ||
      !data.baseline || !Array.isArray(data.alternatives) || data.alternatives.length !== 1 ||
      !data.alternatives[0]) throw new Error('contract');
  return data;
}
