export interface FertilizerScenarioForm {
  input_basis: 'synthetic' | 'operator_supplied';
  source_ref: string;
  nutrient_basis: 'N' | 'P2O5' | 'K2O';
  target_yield_t_ha: string;
  uptake_kg_per_t: string;
  soil_supply_kg_ha: string;
  fertilizer_grade_pct: string;
  use_efficiency: string;
  district_id?: string;
  crop?: string;
  cultivar?: string;
}

type NumericKey = 'target_yield_t_ha' | 'uptake_kg_per_t' | 'soil_supply_kg_ha' |
  'fertilizer_grade_pct' | 'use_efficiency';

export type FertilizerScenarioInput = Omit<FertilizerScenarioForm, NumericKey | 'district_id' | 'crop' | 'cultivar'> &
  Record<NumericKey, number> & { district?: { district_id: string; crop: string; cultivar?: string } };

export interface FertilizerEstimate {
  crop_demand_kg_ha: number;
  net_nutrient_kg_ha: number;
  nutrient_to_apply_kg_ha: number;
  product_kg_ha: number;
}

export interface FertilizerScenarioResponse {
  status?: string;
  inputs?: FertilizerScenarioInput;
  estimate?: FertilizerEstimate;
  district_calibration?: DistrictCalibration;
  source_ref_verified?: boolean;
  lab_supported?: boolean;
  execution_authorized?: boolean;
  local_compliance_evaluated?: boolean;
}

export function buildFertilizerScenario(form: FertilizerScenarioForm): FertilizerScenarioInput | null {
  const source_ref = form.source_ref.trim();
  if (!source_ref || source_ref.length > 500) return null;
  const parse = (text: string): number | null => {
    if (!text.trim()) return null;
    const value = Number(text);
    return Number.isFinite(value) && value >= 0 ? value : null;
  };
  const target_yield_t_ha = parse(form.target_yield_t_ha);
  const uptake_kg_per_t = parse(form.uptake_kg_per_t);
  const soil_supply_kg_ha = parse(form.soil_supply_kg_ha);
  const fertilizer_grade_pct = parse(form.fertilizer_grade_pct);
  const use_efficiency = parse(form.use_efficiency);
  if (target_yield_t_ha === null || uptake_kg_per_t === null || soil_supply_kg_ha === null ||
    fertilizer_grade_pct === null || fertilizer_grade_pct < 1 || fertilizer_grade_pct > 100 ||
    use_efficiency === null || use_efficiency < 0.1 || use_efficiency > 1) return null;
  const district_id = form.district_id?.trim() || '';
  const crop = form.crop?.trim() || '';
  const cultivar = form.cultivar?.trim() || '';
  if ((district_id || crop || cultivar) && (!district_id || !crop ||
    [district_id, crop, cultivar].some(v => v.length > 100))) return null;
  const district = district_id ? { district_id, crop, ...(cultivar ? { cultivar } : {}) } : undefined;
  return { input_basis: form.input_basis, source_ref, nutrient_basis: form.nutrient_basis,
    target_yield_t_ha, uptake_kg_per_t, soil_supply_kg_ha, fertilizer_grade_pct, use_efficiency,
    ...(district ? { district } : {}) };
}

export interface DistrictCalibration {
  status: string;
  district_id: string;
  crop: string;
  variety_requested: string | null;
  tier: string;
  calibration_status: string;
  locally_calibrated: boolean;
  seasonal_demand_factor: number;
  sources: string[];
}

// Compare JSON evidence by value, independent of object key order. Arrays remain ordered.
export function sameFertilizerEvidence(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length &&
      a.every((value, i) => sameFertilizerEvidence(value, b[i]));
  }
  const left = a as Record<string, unknown>, right = b as Record<string, unknown>;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length && keys.every(key =>
    Object.prototype.hasOwnProperty.call(right, key) && sameFertilizerEvidence(left[key], right[key]));
}

function matchesDistrictCalibration(response: FertilizerScenarioResponse, input: FertilizerScenarioInput): boolean {
  const d = input.district, c = response.district_calibration;
  if (!d) return c == null;
  return !!c && c.status === 'resolved' && c.district_id === d.district_id &&
    c.variety_requested === (d.cultivar ?? null) && c.crop === d.crop &&
    ['validated', 'uncalibrated', 'absent'].includes(c.calibration_status) &&
    c.locally_calibrated === (c.calibration_status === 'validated') &&
    (c.locally_calibrated ? ['district_variety', 'district_generic'].includes(c.tier) : c.tier === 'card_baseline') &&
    Number.isFinite(c.seasonal_demand_factor) && c.seasonal_demand_factor > 0 &&
    (c.locally_calibrated || c.seasonal_demand_factor === 1) &&
    // The catalog always emits the crop-card reference, plus the validated regional source.
    Array.isArray(c.sources) && c.sources.length >= (c.locally_calibrated ? 2 : 1) &&
    c.sources.every(s => typeof s === 'string' && !!s.trim()) &&
    (c.tier !== 'district_variety' || !!d.cultivar);
}

export function acceptedFertilizerEstimate(
  response: FertilizerScenarioResponse | undefined,
  input: FertilizerScenarioInput,
): FertilizerEstimate | null {
  if (response?.status !== 'estimated' || response.source_ref_verified !== false ||
    response.lab_supported !== false || response.execution_authorized !== false ||
    response.local_compliance_evaluated !== false || !response.inputs || !response.estimate) return null;
  if (!sameFertilizerEvidence(response.inputs, input) || !matchesDistrictCalibration(response, input)) return null;
  const result = response.estimate;
  if (![result.crop_demand_kg_ha, result.net_nutrient_kg_ha,
    result.nutrient_to_apply_kg_ha, result.product_kg_ha].every(n => Number.isFinite(n) && n >= 0)) return null;
  return result;
}

// The server prices the rounded per-hectare estimate using two ordered multiplications.
// Verify the returned totals; do not substitute a client-computed quote for the server response.
export function matchesFertilizerQuoteTotals(
  estimate: FertilizerEstimate,
  area: number,
  unitPrice: number,
  productKg: number | undefined,
  quotedCost: number | undefined,
): boolean {
  return typeof productKg === 'number' && typeof quotedCost === 'number' &&
    [productKg, quotedCost].every(n => Number.isFinite(n) && n >= 0) &&
    productKg === estimate.product_kg_ha * area && quotedCost === productKg * unitPrice;
}
