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
