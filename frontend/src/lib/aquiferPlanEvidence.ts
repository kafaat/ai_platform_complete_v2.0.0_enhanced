// Read-only consumer of the owner MPC's budget evidence; never authorize a reservation.
const record = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const digest = (v: unknown): v is string => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v);
// The owner serializes Decimal to text. Preserve it exactly; do not recalculate the quota.
const volume = (v: unknown): v is string => typeof v === 'string' && /^\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(v) && Number.isFinite(Number(v));
const instant = (v: unknown): v is string => typeof v === 'string' && /(?:Z|[+-]\d\d:\d\d)$/.test(v) && Number.isFinite(Date.parse(v));

type Period = { budgetId: string; version: string; authorityRef: string; sharedResource: string; start: string; end: string; remaining: string; budgetDigest: string };
export type AquiferPlanEvidence = { kind: 'not_reported' } | { kind: 'invalid' } | { kind: 'available'; digest: string; remaining: string; start: string; end: string; periods: Period[] };

export function readAquiferPlanEvidence(schedule: unknown, fieldId: string): AquiferPlanEvidence {
  const invalid = { kind: 'invalid' } as const;
  if (!record(schedule)) return invalid;
  const sources = schedule.source_digests;
  if (sources !== undefined && !record(sources)) return invalid;
  const hasPin = record(sources) && Object.prototype.hasOwnProperty.call(sources, 'aquifer_allocation_digest');
  if (!Object.prototype.hasOwnProperty.call(schedule, 'aquifer_allocation')) return hasPin ? invalid : { kind: 'not_reported' };
  const pin = record(sources) ? sources.aquifer_allocation_digest : undefined;
  if (!hasPin || !digest(pin)) return invalid;
  const plan = schedule.aquifer_allocation;
  if (!record(plan) || !fieldId.trim() || schedule.field_id !== fieldId || plan.field_id !== fieldId ||
      plan.schema_version !== 'aquifer_plan_budget.v1' || plan.binding_rule !== 'smallest_period_remaining' ||
      plan.operational_authority !== true || !digest(plan.digest) || plan.digest !== pin || !volume(plan.remaining_m3) ||
      !instant(plan.window_start) || !instant(plan.window_end) || Date.parse(plan.window_start) >= Date.parse(plan.window_end) ||
      !Array.isArray(plan.periods) || !plan.periods.length) return invalid;
  const periods: Period[] = [];
  let cursor = Date.parse(plan.window_start);
  for (const p of plan.periods) {
    if (!record(p) || p.schema_version !== 'aquifer_allocation_view.v1' || p.field_id !== fieldId ||
        p.budget_kind !== 'approved' || p.operational_authority !== true || !text(p.budget_id) || !text(p.budget_version) ||
        !text(p.authority_ref) || !text(p.shared_resource_id) || !digest(p.budget_digest) || !digest(p.digest) ||
        !volume(p.remaining_m3) || !instant(p.window_start) || !instant(p.window_end) ||
        Date.parse(p.window_start) !== cursor || Date.parse(p.window_end) <= cursor ||
        Date.parse(p.window_end) > Date.parse(plan.window_end)) return invalid;
    periods.push({ budgetId: p.budget_id, version: p.budget_version, authorityRef: p.authority_ref,
      sharedResource: p.shared_resource_id, start: p.window_start, end: p.window_end, remaining: p.remaining_m3, budgetDigest: p.budget_digest });
    cursor = Date.parse(p.window_end);
  }
  if (cursor !== Date.parse(plan.window_end)) return invalid;
  // The rule names the smallest period; refuse a plan figure that is not it. Number() is monotonic,
  // so the owner's own minimum always compares equal, whatever Decimal text it was written in.
  if (Number(plan.remaining_m3) !== Math.min(...periods.map(p => Number(p.remaining)))) return invalid;
  return { kind: 'available', digest: plan.digest, remaining: plan.remaining_m3, start: plan.window_start, end: plan.window_end, periods };
}
