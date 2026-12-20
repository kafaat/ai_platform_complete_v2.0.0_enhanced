export const energySources = ['grid', 'diesel', 'solar'] as const;
type EnergySource = typeof energySources[number];
type QuantityEvidence = { basis: 'manual' | 'derived'; value: number; limitations: string[] };
type PeriodEvidence = { sourceRef: string; sourceDigest: string; sourceKind: string; representedHours: number; custody: 'stored_tenant_record' | 'caller_supplied'; receivedContentDigest: string; contentVerified: boolean | null; ownerSubject: PeriodSubject; energyScope: EnergyScope };
type EnergyScope = 'irrigation_capability_specific_energy' | 'booster_pump_only';
export type EnergyScopeComparison = 'same_declared_scope' | 'different_or_mixed_scope' | 'manual_scope_unverified' | 'not_reported';

// Consume the owner's classification. Older API responses may retain costs, but never an unqualified ROI.
export function readLifecycleEnergyComparison(value: unknown, roi: number | null): { energyScopeComparison: EnergyScopeComparison; incremental_roi_pct: number | null } | null {
  if (value === undefined) return { energyScopeComparison: 'not_reported', incremental_roi_pct: null };
  if (value !== 'same_declared_scope' && value !== 'different_or_mixed_scope' && value !== 'manual_scope_unverified') return null;
  if (value === 'different_or_mixed_scope' && roi !== null) return null;
  return { energyScopeComparison: value, incremental_roi_pct: roi };
}
// Validate the owner's claim against the owner periods, without calculating costs or ROI.
export function scopeComparisonMatchesPeriods(claim: EnergyScopeComparison, baseline: readonly EnergyScope[], candidate: readonly EnergyScope[]): boolean {
  if (claim === 'not_reported') return true; // legacy response: ROI already withheld
  const base = new Set(baseline);
  const row = new Set(candidate);
  const mixed = base.size > 1 || row.size > 1 || (base.size > 0 && row.size > 0 && [...base].some(scope => !row.has(scope)));
  if (claim === 'different_or_mixed_scope') return mixed;
  if (claim === 'manual_scope_unverified') return !mixed && (base.size === 0 || row.size === 0);
  return !mixed && base.size === 1 && row.size === 1;
}
type PeriodSubject = { fieldId: string | null; seasonId: string | null; windowStart: string | null; solverVersion: string | null; planSourceRef: string | null; status: string | null };

// Read the owner's actual period identity and energy boundary; never infer a season or pump scope.
function periodSubject(row: Record<string, unknown>): { ownerSubject: PeriodSubject; energyScope: EnergyScope } | null {
  const subject = row.subject;
  if (!record(subject)) return null;
  const mpc = row.source_kind === 'hourly_energy_aware_mpc';
  const scope = mpc ? 'irrigation_capability_specific_energy' : 'booster_pump_only';
  if (row.energy_scope !== scope) return null;
  if (!mpc && subject.field_id !== undefined && subject.field_id !== null &&
      (typeof subject.field_id !== 'string' || !subject.field_id.trim())) return null;
  const keys = mpc ? ['field_id', 'season_id', 'horizon_start', 'solver_version', 'status'] : ['plan_source_ref', 'start_at', 'status'];
  if (!keys.every(k => Object.prototype.hasOwnProperty.call(subject, k) && (subject[k] === null || typeof subject[k] === 'string'))) return null;
  const value = (k: string) => typeof subject[k] === 'string' && subject[k].trim() ? subject[k] : null;
  return { energyScope: scope, ownerSubject: { fieldId: value('field_id'), seasonId: mpc ? value('season_id') : null,
    windowStart: value(mpc ? 'horizon_start' : 'start_at'), solverVersion: mpc ? value('solver_version') : null,
    planSourceRef: mpc ? null : value('plan_source_ref'), status: value('status') } };
}
type DerivationEvidence = { digest: string; periods: PeriodEvidence[] };
type CapitalEvidence = { item: string; unit: string; quantity: number; unitPrice: number; amount: number; serviceLifeYears: number; quantitySourceRef?: string; quantitySourceDigest?: string; rateSourceRef?: string };
type IncrementalFinance = { npv: number; irrFraction: number | null; paybackYear: number | null };
type CostRow = {
  finance?: IncrementalFinance;
  source: EnergySource; sourceRef: string; water: QuantityEvidence; energy: QuantityEvidence;
  traceabilityDigest: string; derivation: DerivationEvidence | null; comparableWaterService: boolean; energyScopeComparison: EnergyScopeComparison; capital: CapitalEvidence[];
  capex: number; annual_opex: number; discounted_cost: number; incremental_roi_pct: number | null;
};
export type Comparison = { evaluationDigest?: string; currency: string; options: CostRow[]; sharedCapital: CapitalEvidence[] };
const record = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const nonnegative = (v: unknown): v is number => finite(v) && v >= 0;
const digest = (v: unknown): v is string => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v);
// Mirror only the producer's declared machine identity, never infer tenant ownership.
// null is unbound (pump-only); undefined is malformed or conflicting evidence.
function declaredNetworkField(result: unknown): string | null | undefined {
  if (!record(result)) return undefined;
  const fields = new Set<string>();
  for (const key of ['selected_machines', 'selected_pivots']) {
    if (!Object.prototype.hasOwnProperty.call(result, key)) continue;
    const machines = result[key];
    if (!Array.isArray(machines)) return undefined;
    for (const machine of machines) {
      if (!record(machine) || typeof machine.field_id !== 'string' || !machine.field_id.trim()) return undefined;
      fields.add(machine.field_id);
    }
  }
  return fields.size > 1 ? undefined : [...fields][0] ?? null;
}
// The field workspace owns the selected identity; editable JSON must not override it.
export function bindLifecycleField(submitted: unknown, fieldId?: string): Record<string, unknown> | null {
  if (!record(submitted) || !Array.isArray(submitted.options)) return null;
  for (const option of submitted.options) {
    if (!record(option) || !record(option.derived_from) || !Array.isArray(option.derived_from.periods)) continue;
    for (const period of option.derived_from.periods) {
      if (record(period) && period.source_kind === 'reservoir_booster_hourly_plan' &&
          (!fieldId?.trim() || declaredNetworkField(period.result) !== fieldId)) return null;
    }
  }
  const hasMpc = submitted.options.some(option => record(option) && record(option.derived_from) &&
    Array.isArray(option.derived_from.periods) && option.derived_from.periods.some((period: unknown) =>
      record(period) && period.source_kind === 'hourly_energy_aware_mpc'));
  if (!hasMpc) return submitted.expected_mpc_field_id == null ? submitted : null;
  if (typeof fieldId !== 'string' || !fieldId.trim() ||
      (submitted.expected_mpc_field_id != null && submitted.expected_mpc_field_id !== fieldId)) return null;
  return { ...submitted, expected_mpc_field_id: fieldId };
}

// Only replace manual quantities after the operator explicitly requests a stored recommendation.
export function canAttachStoredMpc(submitted: unknown, fieldId?: string): boolean {
  return !!fieldId?.trim() && record(submitted) && submitted.expected_mpc_field_id == null &&
    Array.isArray(submitted.options) && submitted.options.length === 3 &&
    energySources.every(source => submitted.options instanceof Array &&
      submitted.options.filter(o => record(o) && o.source === source && o.derived_from == null).length === 1);
}

// A persisted blocked recommendation may explain a quota refusal, but cannot supply comparison quantities.
export function readStoredMpcStatus(schedule: unknown, fieldId: string, tenantId: string, expectedSeasonId: string | null): 'verified' | 'degraded' | 'blocked' | null {
  if (!fieldId.trim() || !tenantId.trim() || !record(schedule) || schedule.tenant_id !== tenantId || schedule.field_id !== fieldId ||
      typeof expectedSeasonId !== 'string' || !expectedSeasonId.trim() || schedule.season_id !== expectedSeasonId ||
      schedule.facts_source !== 'server_owned_canonical_truth' || schedule.persistence_status !== 'persisted' ||
      schedule.recommendation_only !== true || schedule.execution_allowed !== false || !digest(schedule.schedule_digest) ||
      schedule.horizon_hours !== 24) return null;
  return schedule.status === 'verified' || schedule.status === 'degraded' || schedule.status === 'blocked' ? schedule.status : null;
}

export function attachStoredMpc(submitted: unknown, schedule: unknown, fieldId: string, tenantId: string, expectedSeasonId: string | null): Record<string, unknown> | null {
  if (!canAttachStoredMpc(submitted, fieldId) || !record(submitted) || !Array.isArray(submitted.options) ||
      !tenantId.trim() || !record(schedule) || schedule.tenant_id !== tenantId || schedule.field_id !== fieldId ||
      typeof expectedSeasonId !== 'string' || !expectedSeasonId.trim() || schedule.season_id !== expectedSeasonId ||
      schedule.facts_source !== 'server_owned_canonical_truth' || schedule.persistence_status !== 'persisted' ||
      schedule.recommendation_only !== true || schedule.execution_allowed !== false ||
      (schedule.status !== 'verified' && schedule.status !== 'degraded') || !digest(schedule.schedule_digest) ||
      schedule.horizon_hours !== 24) return null;
  return { ...submitted, expected_mpc_field_id: fieldId, options: submitted.options.map(option => ({
    ...option, annual_delivered_m3: null, annual_energy_kwh: null,
    derived_from: { method: 'representative_period_scaling.v1', periods: [{
      source_kind: 'hourly_energy_aware_mpc', source_digest: schedule.schedule_digest,
      source_ref: `mpc:${schedule.schedule_digest}`, represented_hours_per_year: schedule.horizon_hours,
    }] },
  })) };
}

// A common-duty price comparison may consume the exact calculator output, but
// never extrapolate a simulated window or claim another power source was simulated.
function networkDerivation(result: unknown, fieldId?: string) {
  if (!fieldId?.trim() || !record(result) || declaredNetworkField(result) !== fieldId ||
      !digest(result.content_digest) || !['pass', 'degraded'].includes(String(result.status)) ||
      !record(result.reservoir_balance)) return null;
  const plan = result.reservoir_balance.hourly_scenario;
  if (!record(plan) || plan.basis !== 'hourly_fixed_duty_planning' ||
      typeof plan.source_ref !== 'string' || !plan.source_ref.trim() || plan.source_ref.length > 512 ||
      !Array.isArray(plan.hours) || !plan.hours.length || plan.hours.length > 8760 ||
      !plan.hours.every(h => record(h) && nonnegative(h.delivered_m3) && nonnegative(h.energy_used_kwh)) ||
      !plan.hours.some(h => h.delivered_m3 > 0) || !plan.hours.some(h => h.energy_used_kwh > 0)) return null;
  return { method: 'representative_period_scaling.v1', periods: [{
    source_kind: 'reservoir_booster_hourly_plan', source_digest: result.content_digest,
    source_ref: plan.source_ref, represented_hours_per_year: plan.hours.length, result,
  }] };
}

export function canAttachNetworkPlan(result: unknown, fieldId?: string): boolean {
  return networkDerivation(result, fieldId) !== null;
}

export function attachNetworkPlan(submitted: unknown, result: unknown, fieldId?: string): Record<string, unknown> | null {
  const derived = networkDerivation(result, fieldId);
  if (!derived || !canAttachStoredMpc(submitted, fieldId) || !record(submitted) || !Array.isArray(submitted.options)) return null;
  return { ...submitted, options: submitted.options.map(option => ({
    ...option, annual_delivered_m3: null, annual_energy_kwh: null,
    derived_from: structuredClone(derived),
  })) };
}

export function matchesAttachedNetworkPlan(submitted: unknown, result: unknown, fieldId?: string): boolean {
  const derived = networkDerivation(result, fieldId);
  return !!derived && record(submitted) && submitted.expected_mpc_field_id == null &&
    Array.isArray(submitted.options) && submitted.options.length === 3 &&
    energySources.every(source => submitted.options instanceof Array && submitted.options.filter(o =>
      record(o) && o.source === source && o.annual_delivered_m3 == null && o.annual_energy_kwh == null &&
      sameJson(o.derived_from, derived)).length === 1);
}

// An MPC subject must match the authenticated tenant even when field identifiers coincide.
export function matchesLifecycleMpcField(period: Record<string, unknown>, expected: unknown, expectedTenant: string): boolean {
  return period.source_kind !== 'hourly_energy_aware_mpc' ||
    (typeof expectedTenant === 'string' && !!expectedTenant.trim() && record(period.subject) &&
      period.subject.tenant_id === expectedTenant &&
      (expected == null || (typeof expected === 'string' && period.subject.field_id === expected)));
}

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
// Resolve the exact owner periods; a valid-looking digest alone does not bind a schedule.
function derivationEvidence(provenance: Record<string, unknown>, submitted: unknown, water: QuantityEvidence, energy: QuantityEvidence, expectedField: unknown, expectedTenant: string, workspaceField?: string): DerivationEvidence | null {
  const actual = provenance.derivation;
  if (!record(submitted) || !record(actual) || submitted.method !== 'representative_period_scaling.v1' ||
      actual.method !== submitted.method || !digest(actual.derivation_digest) ||
      !Array.isArray(submitted.periods) || !Array.isArray(actual.periods) || !submitted.periods.length ||
      actual.periods.length !== submitted.periods.length || actual.annual_water_m3 !== water.value ||
      actual.annual_energy_kwh !== energy.value) return null;
  const periods: PeriodEvidence[] = [];
  for (let i = 0; i < submitted.periods.length; i++) {
    const input = submitted.periods[i]; const row = actual.periods[i];
    if (!record(input)) return null;
    const custody = input.result == null ? 'stored_tenant_record' : 'caller_supplied';
    if (!record(row) || !digest(input.source_digest) || row.source_digest !== input.source_digest ||
        typeof input.source_ref !== 'string' || row.source_ref !== input.source_ref ||
        (row.source_kind !== 'hourly_energy_aware_mpc' && row.source_kind !== 'reservoir_booster_hourly_plan') ||
        row.source_kind !== input.source_kind || !matchesLifecycleMpcField(row, expectedField, expectedTenant) || !finite(row.represented_hours_per_year) ||
        row.represented_hours_per_year !== input.represented_hours_per_year ||
        row.source_custody !== custody ||
        !digest(row.received_content_digest) || !(row.source_content_verified === null || typeof row.source_content_verified === 'boolean')) return null;
    const identity = periodSubject(row);
    if (!identity) return null;
    if (row.source_kind === 'reservoir_booster_hourly_plan') {
      const declared = declaredNetworkField(input.result);
      if (declared === undefined || identity.ownerSubject.fieldId !== declared ||
          (workspaceField != null && declared !== workspaceField) ||
          custody !== 'caller_supplied' || row.source_content_verified === true) return null;
    }
    periods.push({ ...identity, sourceRef: input.source_ref, sourceDigest: input.source_digest, sourceKind: row.source_kind,
      representedHours: row.represented_hours_per_year, custody,
      receivedContentDigest: row.received_content_digest, contentVerified: row.source_content_verified });
  }
  if (!sameJson(actual.source_digests, periods.map(p => p.sourceDigest))) return null;
  for (const q of [provenance.annual_delivered_m3, provenance.annual_energy_kwh]) {
    if (!record(q) || q.method !== actual.method || q.derivation_digest !== actual.derivation_digest ||
        !sameJson(q.source_digests, actual.source_digests) || !sameJson(q.limitations, actual.limitations) ||
        !sameJson(q.unverified_source_digests, actual.unverified_source_digests) ||
        !sameJson(q.caller_supplied_unverified_fields, actual.caller_supplied_unverified_fields)) return null;
  }
  return { digest: actual.derivation_digest, periods };
}

function normalizedSpecs(items: unknown): unknown {
  return Array.isArray(items) ? items.map(item => record(item) ? { ...item, specification: item.specification ?? null } : item) : items;
}
function normalizedItems(items: unknown): unknown {
  return Array.isArray(items) ? items.map(item => record(item) ? { ...item, source_ref: item.source_ref ?? null, specification: item.specification ?? null } : item) : items;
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
      ...(item.specification != null && { specification: item.specification }), quantity_source_digest: item.source_digest, quantity_source_ref: item.source_ref ?? null, rate_source_ref: rate.source_ref });
  }
  return lines;
}
function capitalEvidence(actual: unknown, expected: Record<string, unknown>[]): CapitalEvidence[] | null {
  if (!Array.isArray(actual) || actual.length !== expected.length) return null;
  const out: CapitalEvidence[] = [];
  for (let i = 0; i < expected.length; i++) {
    const line: unknown = actual[i];
    if (!record(line) || !Object.keys(expected[i]).every(k => k === 'specification' ? sameJson(line[k] ?? null, expected[i][k] ?? null) : sameJson(line[k], expected[i][k])) ||
        !sameJson(line.specification ?? null, expected[i].specification ?? null) ||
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
export function readLifecycleEvidence(data: unknown, areaHa: number, submitted: unknown, expectedTenant: string, workspaceField?: string): Comparison | null {
  if (!record(data) || data.area_ha !== areaHa || !record(submitted) || !Array.isArray(submitted.options)) return null;
  const result = data.lifecycle_scenario;
  if (!record(result) || typeof result.currency !== 'string' || result.currency !== submitted.currency ||
      result.horizon_years !== submitted.horizon_years || result.discount_rate !== submitted.discount_rate ||
      result.baseline !== submitted.baseline || !Array.isArray(result.options) || result.options.length !== 3 || submitted.options.length !== 3) return null;
  const evaluationDigest = result.evaluation_digest;
  if (evaluationDigest !== undefined && !digest(evaluationDigest)) return null;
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
        !sameJson(normalizedSpecs(row.assumptions.boq ?? []), normalizedSpecs(input.boq ?? [])) || !sameJson(normalizedItems(row.assumptions.quantity_items ?? []), normalizedItems(input.quantity_items ?? [])) ||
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
    const derivation = derived ? derivationEvidence(row.quantity_provenance, input.derived_from, water, energy, submitted.expected_mpc_field_id, expectedTenant, workspaceField ?? (typeof submitted.expected_mpc_field_id === 'string' ? submitted.expected_mpc_field_id : undefined)) : null;
    if (derived && !derivation) return null;
    const energyComparison = readLifecycleEnergyComparison(row.energy_scope_comparison, row.incremental_roi_pct);
    if (!energyComparison) return null;
    let finance: IncrementalFinance | undefined;
    if (row.incremental_finance != null) {
      const details = row.incremental_finance;
      if (!evaluationDigest || source === result.baseline || !row.comparable_water_service ||
          !record(details) || details.scope !== energyComparison.energyScopeComparison ||
          !['same_declared_scope', 'manual_scope_unverified'].includes(energyComparison.energyScopeComparison) ||
          details.basis !== 'baseline_minus_option_costs_end_of_year' || !finite(details.npv)) return null;
      const irr = details.irr_fraction;
      const payback = details.sustained_simple_payback_year;
      if (typeof details.irr_status !== 'string' || (details.irr_status === 'unique'
        ? !finite(irr) || irr <= -1 : irr !== null)) return null;
      if (payback !== null && (!finite(payback) || !Number.isInteger(payback) ||
          payback < 1 || !finite(result.horizon_years) || payback > result.horizon_years)) return null;
      finance = { npv: details.npv, irrFraction: finite(irr) ? irr : null, paybackYear: payback };
    }
    options.push({ ...(finance && { finance }), source, sourceRef: input.source_ref, water, energy, derivation, traceabilityDigest: row.traceability_digest,
      comparableWaterService: row.comparable_water_service, capital: capital.slice(0, expected.length), capex: row.capex, annual_opex: row.annual_opex,
      discounted_cost: row.discounted_cost, ...energyComparison });
  }
  const baseline = options.find(option => option.source === result.baseline);
  if (!baseline) return null;
  const scopes = (option: CostRow) => option.derivation?.periods.map(period => period.energyScope) ?? [];
  if (!options.every(option => scopeComparisonMatchesPeriods(option.energyScopeComparison, scopes(baseline), scopes(option)))) return null;
  return { ...(evaluationDigest && { evaluationDigest }), currency: result.currency, options, sharedCapital };
}

// Only a unique, field-owned active season can authorize the stored recommendation link.
export function selectLifecycleMpcSeason(fieldId: string | null | undefined, seasons: readonly { field_id: string; season_id: string; status: string }[] | undefined, unavailable: boolean): string | null {
  if (unavailable || !fieldId || !Array.isArray(seasons)) return null;
  // The field-scoped owner response must identify this field on every row.
  if (seasons.some(s => s.field_id !== fieldId)) return null;
  const active = seasons.filter(s => s.status === 'active');
  if (active.length !== 1) return null;
  const id = active[0].season_id;
  if (typeof id !== 'string' || !id.trim() || seasons.filter(s => s.season_id === id).length !== 1) return null;
  return id;
}
