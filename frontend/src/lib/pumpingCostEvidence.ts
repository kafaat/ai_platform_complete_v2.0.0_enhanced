// The owner endpoint echoes the submitted scenario and area. Never present an
// estimate for another subject, even if it arrives on the current request.
type ScenarioInputs = Record<string, string | number>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function matchesPumpingCostSubject(
  response: unknown, areaHa: number, expected: ScenarioInputs,
): boolean {
  if (!isRecord(response) || response.area_ha !== areaHa) return false;
  const scenario = response.water_cost_scenario;
  if (!isRecord(scenario) || scenario.source_ref !== expected.source_ref ||
      scenario.input_basis !== expected.input_basis || !isRecord(scenario.inputs)) return false;
  // The solar engine supplies this explicit aquifer-depletion warning. A
  // price-only result must not silently lose that diagnostic on the way to UI.
  if (scenario.status === 'estimated' && expected.pump_type === 'solar' &&
      (!isRecord(scenario.estimate) || !isRecord(scenario.estimate.per_m3) ||
       scenario.estimate.per_m3.depletion_warning !== true)) return false;
  const echoed = scenario.inputs;
  return Object.keys(echoed).length === Object.keys(expected).length &&
    Object.entries(expected).every(([key, value]) =>
      Object.prototype.hasOwnProperty.call(echoed, key) && echoed[key] === value);
}

// A pricing-volume comparison is diagnostic only. It cannot certify well yield,
// seasonal/annual availability, shared aquifer rights or execution permission.
export function solarReferenceMessage(estimate: unknown): string {
  const unavailable = 'مقارنة حجم الضخ بالمرجع السنوي غير متاحة؛ لا تُستنتج منها سعة ضخ.';
  if (!isRecord(estimate) || !isRecord(estimate.solar_reference_comparison)) return unavailable;
  const comparison = estimate.solar_reference_comparison;
  if (comparison.capacity_verified !== false ||
      comparison.basis !== 'dust_and_depth_adjusted_pricing_reference' ||
      typeof comparison.annual_reference_m3 !== 'number' ||
      !Number.isFinite(comparison.annual_reference_m3) || comparison.annual_reference_m3 <= 0) return unavailable;
  const prefix = comparison.status === 'exceeds_reference' ? 'يتجاوز حجم الضخ الموسمي المرجع السنوي' :
    comparison.status === 'within_reference' ? 'لا يتجاوز حجم الضخ الموسمي المرجع السنوي' : null;
  if (!prefix) return unavailable;
  return `${prefix} (مرجع التسعير: ${comparison.annual_reference_m3} م³). المقارنة لموسم منفرد وليست قدرة مقاسة أو ميزانية سحب مشتركة.`;
}
