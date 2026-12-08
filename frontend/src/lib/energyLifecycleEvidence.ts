export const energySources = ['grid', 'diesel', 'solar'] as const;
type EnergySource = typeof energySources[number];
type QuantityEvidence = { basis: 'manual' | 'derived'; value: number; limitations: string[] };
type CostRow = {
  source: EnergySource; sourceRef: string; water: QuantityEvidence; energy: QuantityEvidence;
  traceabilityDigest: string; comparableWaterService: boolean;
  capex: number; annual_opex: number; discounted_cost: number; incremental_roi_pct: number | null;
};
export type Comparison = { currency: string; options: CostRow[] };
const record = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const nonnegative = (v: unknown): v is number => finite(v) && v >= 0;
const digest = (v: unknown): v is string => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v);
function quantity(v: unknown, assumption: unknown, derived: boolean, submitted: unknown): QuantityEvidence | null {
  if (!record(v) || !finite(v.value) || v.value <= 0 || v.value !== assumption) return null;
  if (!derived) return v.basis === 'manual' && v.value === submitted ? { basis: 'manual', value: v.value, limitations: [] } : null;
  if (v.basis !== 'derived' || !digest(v.derivation_digest) || !Array.isArray(v.limitations) || !v.limitations.every((x: unknown) => typeof x === 'string')) return null;
  return { basis: 'derived', value: v.value, limitations: v.limitations };
}

// Consume the owner's provenance rather than interpreting a three-row table as proof.
export function readLifecycleEvidence(data: unknown, areaHa: number, submitted: unknown): Comparison | null {
  if (!record(data) || data.area_ha !== areaHa || !record(submitted) || !Array.isArray(submitted.options)) return null;
  const result = data.lifecycle_scenario;
  if (!record(result) || typeof result.currency !== 'string' || result.currency !== submitted.currency ||
      result.horizon_years !== submitted.horizon_years || result.discount_rate !== submitted.discount_rate ||
      result.baseline !== submitted.baseline || !Array.isArray(result.options) || result.options.length !== 3 || submitted.options.length !== 3) return null;
  const options: CostRow[] = [];
  for (const source of energySources) {
    const matches = result.options.filter((r: unknown) => record(r) && r.source === source);
    const inputs = submitted.options.filter((r: unknown) => record(r) && r.source === source);
    if (matches.length !== 1 || inputs.length !== 1) return null;
    const row = matches[0]; const input = inputs[0];
    if (!record(row) || !record(input) || !record(row.assumptions) || !record(row.quantity_provenance) ||
        typeof input.source_ref !== 'string' || !input.source_ref.trim() || row.assumptions.source_ref !== input.source_ref ||
        !digest(row.traceability_digest) || typeof row.comparable_water_service !== 'boolean' ||
        !nonnegative(row.capex) || !nonnegative(row.annual_opex) || !nonnegative(row.discounted_cost) ||
        !(row.incremental_roi_pct === null || finite(row.incremental_roi_pct)) ||
        (!row.comparable_water_service && row.incremental_roi_pct !== null)) return null;
    const derived = input.derived_from != null;
    const water = quantity(row.quantity_provenance.annual_delivered_m3, row.assumptions.annual_delivered_m3, derived, input.annual_delivered_m3);
    const energy = quantity(row.quantity_provenance.annual_energy_kwh, row.assumptions.annual_energy_kwh, derived, input.annual_energy_kwh);
    if (!water || !energy) return null;
    options.push({ source, sourceRef: input.source_ref, water, energy, traceabilityDigest: row.traceability_digest,
      comparableWaterService: row.comparable_water_service, capex: row.capex, annual_opex: row.annual_opex,
      discounted_cost: row.discounted_cost, incremental_roi_pct: row.incremental_roi_pct });
  }
  return { currency: result.currency, options };
}
