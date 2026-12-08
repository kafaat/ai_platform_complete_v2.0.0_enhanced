export const energySources = ['grid', 'diesel', 'solar'] as const;
type EnergySource = typeof energySources[number];
type QuantityEvidence = { basis: 'manual' | 'derived'; value: number; limitations: string[] };
type CapitalEvidence = { item: string; unit: string; quantity: number; unitPrice: number; amount: number; serviceLifeYears: number; quantitySourceRef?: string; quantitySourceDigest?: string; rateSourceRef?: string };
type CostRow = {
  source: EnergySource; sourceRef: string; water: QuantityEvidence; energy: QuantityEvidence;
  traceabilityDigest: string; comparableWaterService: boolean; capital: CapitalEvidence[];
  capex: number; annual_opex: number; discounted_cost: number; incremental_roi_pct: number | null;
};
export type Comparison = { currency: string; options: CostRow[]; sharedCapital: CapitalEvidence[] };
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

// The owner returns costed inputs and capital lines; keep their identity, not a second cost engine.
function sameJson(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => sameJson(v, b[i]));
  if (!record(a) || !record(b)) return false;
  return Object.keys(a).length === Object.keys(b).length && Object.keys(a).every(k => Object.prototype.hasOwnProperty.call(b, k) && sameJson(a[k], b[k]));
}
function normalizedItems(items: unknown): unknown {
  return Array.isArray(items) ? items.map(item => record(item) ? { ...item, source_ref: item.source_ref ?? null } : item) : items;
}
function pricedLines(items: unknown, rates: unknown, scope: 'scenario' | 'option'): Record<string, unknown>[] | null {
  if (!Array.isArray(items) || !Array.isArray(rates)) return null;
  const lines: Record<string, unknown>[] = [];
  for (const item of items) {
    if (!record(item)) return null;
    const matches = rates.filter(rate => record(rate) && rate.item_code === item.item_code);
    if (matches.length !== 1 || !record(matches[0]) || matches[0].unit !== item.unit) return null;
    const rate = matches[0];
    lines.push({ basis: 'quantity_item', scope, item: item.item_code, item_code: item.item_code, unit: item.unit,
      quantity: item.quantity, unit_price: rate.unit_price, service_life_years: rate.service_life_years,
      quantity_source_digest: item.source_digest, quantity_source_ref: item.source_ref ?? null, rate_source_ref: rate.source_ref });
  }
  return lines;
}
function capitalEvidence(actual: unknown, expected: Record<string, unknown>[]): CapitalEvidence[] | null {
  if (!Array.isArray(actual) || actual.length !== expected.length) return null;
  const out: CapitalEvidence[] = [];
  for (let i = 0; i < expected.length; i++) {
    const line: unknown = actual[i];
    if (!record(line) || !Object.keys(expected[i]).every(k => sameJson(line[k], expected[i][k])) ||
        typeof line.item !== 'string' || typeof line.unit !== 'string' || !finite(line.quantity) || line.quantity <= 0 ||
        !nonnegative(line.unit_price) || !nonnegative(line.amount) || !finite(line.service_life_years) || line.service_life_years < 1) return null;
    out.push({ item: line.item, unit: line.unit, quantity: line.quantity, unitPrice: line.unit_price, amount: line.amount, serviceLifeYears: line.service_life_years,
      quantitySourceRef: typeof line.quantity_source_ref === 'string' ? line.quantity_source_ref : undefined,
      quantitySourceDigest: typeof line.quantity_source_digest === 'string' ? line.quantity_source_digest : undefined,
      rateSourceRef: typeof line.rate_source_ref === 'string' ? line.rate_source_ref : undefined });
  }
  return out;
}

// Consume the owner's provenance rather than interpreting a three-row table as proof.
export function readLifecycleEvidence(data: unknown, areaHa: number, submitted: unknown): Comparison | null {
  if (!record(data) || data.area_ha !== areaHa || !record(submitted) || !Array.isArray(submitted.options)) return null;
  const result = data.lifecycle_scenario;
  if (!record(result) || typeof result.currency !== 'string' || result.currency !== submitted.currency ||
      result.horizon_years !== submitted.horizon_years || result.discount_rate !== submitted.discount_rate ||
      result.baseline !== submitted.baseline || !Array.isArray(result.options) || result.options.length !== 3 || submitted.options.length !== 3) return null;
  const sharedExpected = pricedLines(submitted.shared_quantity_items ?? [], submitted.shared_unit_rates ?? [], 'scenario');
  if (!sharedExpected) return null;
  const sharedCapital = capitalEvidence(result.shared_boq_lines, sharedExpected);
  if (!sharedCapital) return null;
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
    if (row.assumptions.annual_maintenance !== input.annual_maintenance || row.assumptions.energy_price_per_kwh !== input.energy_price_per_kwh ||
        !sameJson(row.assumptions.boq ?? [], input.boq ?? []) || !sameJson(normalizedItems(row.assumptions.quantity_items ?? []), normalizedItems(input.quantity_items ?? [])) ||
        !sameJson(row.assumptions.unit_rates ?? [], input.unit_rates ?? [])) return null;
    const quoted = input.boq ?? [];
    if (!Array.isArray(quoted) || !quoted.every(record)) return null;
    const ownExpected = pricedLines(input.quantity_items ?? [], input.unit_rates ?? [], 'option');
    if (!ownExpected) return null;
    const expected = [...quoted.map(line => ({...line, basis: 'quoted'})), ...ownExpected];
    const capital = capitalEvidence(row.boq_lines, [...expected, ...sharedExpected]);
    if (!capital || expected.length + sharedExpected.length === 0) return null;
    const derived = input.derived_from != null;
    const water = quantity(row.quantity_provenance.annual_delivered_m3, row.assumptions.annual_delivered_m3, derived, input.annual_delivered_m3);
    const energy = quantity(row.quantity_provenance.annual_energy_kwh, row.assumptions.annual_energy_kwh, derived, input.annual_energy_kwh);
    if (!water || !energy) return null;
    options.push({ source, sourceRef: input.source_ref, water, energy, traceabilityDigest: row.traceability_digest,
      comparableWaterService: row.comparable_water_service, capital: capital.slice(0, expected.length), capex: row.capex, annual_opex: row.annual_opex,
      discounted_cost: row.discounted_cost, incremental_roi_pct: row.incremental_roi_pct });
  }
  return { currency: result.currency, options, sharedCapital };
}
