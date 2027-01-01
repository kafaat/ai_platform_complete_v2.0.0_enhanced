import { kongApi } from './client';

export const metricKeys = [
  'yield_kg_ha', 'withdrawal_m3_ha', 'pumping_kwh_ha', 'kg_per_m3',
  'kg_per_kwh', 'kwh_per_m3', 'margin_per_ha', 'pumping_kg_co2e_ha',
] as const;
export type Metric = typeof metricKeys[number];
export const periods = [
  'baseline', 'current', 'change', 'control_baseline', 'control', 'control_change', 'difference_in_differences',
] as const;
export type OwnerEconomics = {
  causal_attribution: false;
  emissions?: {
    basis: 'recorded_activities_only'; matched_activities: number; sha256: string;
    diesel_kg_co2e: number | null; fertilizer_kg_co2e: number | null;
    grid_kg_co2e: number | null; covered_total_kg_co2e: number;
  };
  task_bookings: Array<{
    currency: string; income: string | null; cost: string | null; booked_margin: string | null;
    entries_sha256: string; booked_return_on_cost_pct?: string | null;
  }>;
  pump_registry: { revision: string; matched_readings: number; sha256: string } | null;
};
export type SeasonalPlan = {
  crop: string; target_yield_t_ha: number;
  advisory_only: true; requires_agronomist_review: true;
  evidence_ids: Record<string, string>;
  balances: Array<{
    assumptions: { nutrient_basis: 'N' | 'P2O5' | 'K2O'; supply_reference: string; fertilizer_grade_pct: number };
    product_kg_ha: number;
    uptake_curve: { stages: Array<{ stage: string; budget_product_kg_ha: number }> };
  }>;
};
export const contrasts = ['B_minus_A', 'C_minus_A', 'C_minus_B'] as const;
export type Cohort = {
  group_id: string;
  network: {
    farmer_count: number; lead_count: number; member_count: number;
    lead_fields: Array<{ field_id: string; season_id: string }>;
    registered_fields: number; recommended_fields: number; accepted_fields: number;
    observed_fields: number; adoption_rate: number | null;
  };
  comparison: {
    status: 'blocked' | 'partial' | 'descriptive'; reason: string | null;
    assignment: 'declared'; causal_claim: false; promotion_signal: false;
    exposure_status?: 'unverified' | 'attested';
    sensitivity?: Partial<Record<Metric, {
      B_sd: number; C_sd: number; C_minus_B_min: number; C_minus_B_max: number;
    } | null>>;
    matched_pairs: { B: number; C: number }; min_replications: number;
    currency: string | null;
    metrics: Partial<Record<Metric, Record<typeof contrasts[number], number> | null>>;
  };
};
export type Impact = {
  owner_economics?: OwnerEconomics | null;
  status: 'partial' | 'complete';
  evidence_status: 'reported';
  causal_claim: false;
  promotion_signal: false;
  matched_pairs: number;
  trial_min_replications: number;
  emissions_scope: 'estimated_grid_pumping_electricity_only';
  savings_claim: { status: 'not_established' };
  currency: string | null;
} & Record<typeof periods[number], Record<Metric, number | null>>;

export type Verdict = 'reviewed' | 'disputed';
export type ExtensionReport = {
  cohort?: Cohort | null;
  seasonal_plan?: SeasonalPlan | null;
  field_id: string;
  season_id: string;
  revision: number;
  review_status: 'unregistered' | 'pending' | Verdict;
  advisory_only: true;
  consent_active: boolean;
  can_review: boolean;
  reviewable_arm?: 'B' | 'C';
  /** Visible only to the owner or enrolled farmer (server permission). */
  reviewer_id?: string | null;
  expires_at?: string | null;
  impact: Impact | null;
  /** False once the stored comparison no longer matches the records it was made from. */
  impact_evidence_current: boolean | null;
  events: Array<{ revision: number; kind: string; recorded_at: string; event_id: string }>;
};

type Scope = { fieldId: string; seasonId: string; expectedAuthScope: string; signal: AbortSignal };

const count = (value: number) => Number.isSafeInteger(value) && value >= 0;
const label = (value: string) => typeof value === 'string' && !!value.trim() && !/\p{Cc}/u.test(value);
const currency = (value: string) => typeof value === 'string' && /^[A-Z]{3}$/.test(value);
const digest = (value: string) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const amount = (value: string | null) => value === null || (typeof value === 'string' && /^-?\d+(?:\.\d+)?$/.test(value));

function validEconomics({ causal_attribution, pump_registry: pump, task_bookings: rows, emissions }: OwnerEconomics) {
  if (emissions !== undefined) {
    if (!emissions || emissions.basis !== 'recorded_activities_only' || !digest(emissions.sha256)
      || !count(emissions.matched_activities)) return false;
    const { diesel_kg_co2e: fuel, fertilizer_kg_co2e: fertilizer, grid_kg_co2e: grid, covered_total_kg_co2e: total } = emissions;
    const sources = [fuel, fertilizer].filter(v => v !== null).length;
    if ((!sources && grid === null) || (grid !== null && !pump)
      || (sources === 0) !== (emissions.matched_activities === 0) || sources > emissions.matched_activities
      || ![fuel, fertilizer, grid].every(v => v === null || (Number.isFinite(v) && v >= 0))
      || !Number.isFinite(total) || total < 0
      || Math.abs((fuel ?? 0) + (fertilizer ?? 0) + (grid ?? 0) - total) > 1e-12 * total) return false;
  }
  return causal_attribution === false && Array.isArray(rows)
    && (pump === null ? rows.length > 0 || !!emissions : label(pump?.revision) && digest(pump.sha256)
      && count(pump.matched_readings) && pump.matched_readings > 0)
    && rows.every(row => currency(row?.currency) && digest(row.entries_sha256)
      && [row.income, row.cost, row.booked_margin].every(amount)
      && (row.booked_return_on_cost_pct == null || (row.booked_margin !== null && Number(row.cost) > 0
        && typeof row.booked_return_on_cost_pct === 'string' && /^-?\d+\.\d{4}$/.test(row.booked_return_on_cost_pct)))
      && (row.booked_margin === null) === (row.income === null || row.cost === null))
    && new Set(rows.map(row => row.currency)).size === rows.length;
}

function validSeasonalPlan(plan: SeasonalPlan) {
  return plan.advisory_only === true && plan.requires_agronomist_review === true
    && label(plan.crop) && Number.isFinite(plan.target_yield_t_ha) && plan.target_yield_t_ha > 0
    && !!plan.evidence_ids && typeof plan.evidence_ids === 'object' && !Array.isArray(plan.evidence_ids)
    && Object.keys(plan.evidence_ids).length > 0 && Object.values(plan.evidence_ids).every(label)
    && Array.isArray(plan.balances) && plan.balances.length > 0
    && plan.balances.every(line => {
      const assumptions = line?.assumptions;
      const stages = line?.uptake_curve?.stages;
      return ['N','P2O5','K2O'].includes(assumptions?.nutrient_basis) && label(assumptions.supply_reference)
        && Number.isFinite(assumptions.fertilizer_grade_pct) && assumptions.fertilizer_grade_pct >= 1
        && assumptions.fertilizer_grade_pct <= 100 && Number.isFinite(line.product_kg_ha) && line.product_kg_ha >= 0
        && Array.isArray(stages) && stages.length > 0 && stages.every(stage => label(stage?.stage)
          && Number.isFinite(stage.budget_product_kg_ha) && stage.budget_product_kg_ha >= 0)
        && stages.reduce((sum, stage) => sum + Math.round(stage.budget_product_kg_ha * 100), 0)
          === Math.round(line.product_kg_ha * 100);
    })
    && new Set(plan.balances.map(line => line.assumptions.nutrient_basis)).size === plan.balances.length;
}

function validCohort({ group_id, network: n, comparison: c }: Cohort) {
  if (!label(group_id) || !n || !c || c.assignment !== 'declared' || c.causal_claim !== false
    || c.promotion_signal !== false || (c.currency !== null && !currency(c.currency))
    || ![n.farmer_count, n.lead_count, n.member_count, n.registered_fields, n.recommended_fields,
      n.accepted_fields, n.observed_fields, c.min_replications, c.matched_pairs?.B, c.matched_pairs?.C].every(count)
    || n.farmer_count !== n.lead_count + n.member_count || n.farmer_count > n.registered_fields
    || n.observed_fields > n.accepted_fields || n.accepted_fields > n.recommended_fields
    || n.recommended_fields > n.registered_fields
    || n.adoption_rate !== (n.recommended_fields ? n.observed_fields / n.recommended_fields : null)
    || !Array.isArray(n.lead_fields) || n.lead_fields.length < n.lead_count || n.lead_fields.length > n.registered_fields
    || !n.lead_fields.every(field => label(field?.field_id) && label(field.season_id))
    || !c.metrics || typeof c.metrics !== 'object' || Array.isArray(c.metrics) || !c.min_replications) return false;
  if (c.exposure_status === 'attested') {
    if (c.status === 'blocked' || !metricKeys.every(key => {
      const row = c.sensitivity?.[key];
      if (c.metrics[key] === null) return row === null;
      return !!row && [row.B_sd, row.C_sd, row.C_minus_B_min, row.C_minus_B_max].every(Number.isFinite)
        && row.B_sd >= 0 && row.C_sd >= 0 && row.C_minus_B_min <= row.C_minus_B_max;
    })) return false;
  } else if ((c.exposure_status !== undefined && c.exposure_status !== 'unverified')
    || Object.keys(c.sensitivity ?? {}).length) return false;
  if (c.status === 'blocked') return !!c.reason && typeof c.reason === 'string' && !Object.keys(c.metrics).length;
  return ['partial', 'descriptive'].includes(c.status) && c.reason === null
    && Math.min(c.matched_pairs.B, c.matched_pairs.C) >= c.min_replications
    && c.matched_pairs.B + c.matched_pairs.C <= n.registered_fields
    && (c.currency !== null || c.metrics.margin_per_ha === null)
    && metricKeys.every(key => c.metrics[key] === null ? c.status === 'partial'
      : contrasts.every(contrast => Number.isFinite(c.metrics[key]?.[contrast])));
}

function validImpact(impact: Impact): boolean {
  return impact?.causal_claim === false && impact.evidence_status === 'reported'
    && impact.promotion_signal === false && impact.savings_claim?.status === 'not_established'
    && impact.emissions_scope === 'estimated_grid_pumping_electricity_only'
    && Number.isSafeInteger(impact.matched_pairs) && impact.matched_pairs > 0
    && Number.isSafeInteger(impact.trial_min_replications) && impact.trial_min_replications > 0
    && ['partial', 'complete'].includes(impact.status)
    && (impact.currency === null || currency(impact.currency))
    && (impact.owner_economics == null || validEconomics(impact.owner_economics))
    && periods.every(period => {
      const row = impact[period];
      return (row?.margin_per_ha === null || impact.currency !== null)
        && metricKeys.every(key => row?.[key] === null || Number.isFinite(row?.[key]));
    });
}

async function readRecord<T>({ fieldId, seasonId, expectedAuthScope, signal }: Scope) {
  const { data } = await kongApi.get<T>('/api/v1/decision/impact', {
    params: { field_id: fieldId, extension_season_id: seasonId }, expectedAuthScope, signal,
  });
  return data;
}

export async function fetchExtensionReport(scope: Scope) {
  const { fieldId, seasonId } = scope;
  const data = await readRecord<ExtensionReport>(scope);
  // The legacy, unscoped decision summary on this same path is never seasonal evidence.
  if (data?.field_id !== fieldId || data.season_id !== seasonId || data.advisory_only !== true
    || !Number.isSafeInteger(data.revision) || data.revision < 0
    || !['unregistered', 'pending', 'reviewed', 'disputed'].includes(data.review_status)
    || (data.reviewable_arm != null && (!['B','C'].includes(data.reviewable_arm) || !data.can_review || !data.consent_active))
    || typeof data.consent_active !== 'boolean' || typeof data.can_review !== 'boolean'
    || ((data.reviewer_id != null || data.expires_at != null)
      && (!data.consent_active || typeof data.reviewer_id !== 'string' || !data.reviewer_id.trim()
        || /\p{Cc}/u.test(data.reviewer_id) || data.reviewer_id.length > 50
        || typeof data.expires_at !== 'string' || !Number.isFinite(Date.parse(data.expires_at))))
    || !Array.isArray(data.events) || data.events.length !== data.revision
    || !data.events.every((event, index) =>
      event?.revision === index + 1 && typeof event.kind === 'string'
      && typeof event.event_id === 'string' && typeof event.recorded_at === 'string'
      && Number.isFinite(Date.parse(event.recorded_at)))
    || (data.cohort != null && !validCohort(data.cohort))
    || (data.seasonal_plan != null && !validSeasonalPlan(data.seasonal_plan))
    || (data.impact !== null && !validImpact(data.impact))
    || (data.impact === null ? data.impact_evidence_current !== null : typeof data.impact_evidence_current !== 'boolean')
    || data.events.some(event => event.kind === 'impact') !== (data.impact !== null)
    || data.events.some(event => event.kind === 'review') !== ['reviewed', 'disputed'].includes(data.review_status)
    || (data.review_status === 'unregistered') !== (data.revision === 0)
    || new Set(data.events.map(event => event.event_id)).size !== data.events.length) {
    throw new Error('Invalid scoped impact report');
  }
  return data;
}

export type FarmerRecord = Pick<ExtensionReport, 'field_id' | 'season_id' | 'revision' | 'consent_active' | 'advisory_only'> & {
  pending_task_id: string | null;
  pending_task_type: string | null;
  pending_task_stale?: boolean;
  pending_scouting_reason?: string | null;
  farmer_decision: 'accepted' | 'rejected' | null;
  decision_reason: string | null;
  reviewer_id: string | null;
  expires_at: string | null;
};
export type FarmerAction =
  | { kind: 'response'; task_id: string; decision: 'accepted' | 'rejected'; reason: string }
  | ({ kind: 'consent'; reviewer_id: string; purpose: 'impact_review' }
    & ({ grant: true; expires_at: string } | { grant: false }));

export async function fetchFarmerRecord(scope: Scope) {
  const row = await readRecord<FarmerRecord>(scope);
  const text = (value: unknown) => typeof value === 'string' && value.trim().length > 0;
  if (row?.field_id !== scope.fieldId || row.season_id !== scope.seasonId || row.advisory_only !== true
    || !Number.isSafeInteger(row.revision) || row.revision < 1 || 'impact' in row || 'events' in row
    || (row.pending_task_id === null ? row.pending_task_type !== null
      : !text(row.pending_task_id) || !text(row.pending_task_type))
    || (row.pending_task_stale !== undefined && typeof row.pending_task_stale !== 'boolean')
    || (row.pending_task_stale && (row.pending_task_id === null || row.pending_scouting_reason != null))
    || (row.pending_scouting_reason != null
      && (row.pending_task_type !== 'scouting' || !text(row.pending_scouting_reason)))
    || (row.farmer_decision === null ? row.decision_reason !== null
      : !['accepted', 'rejected'].includes(row.farmer_decision) || !text(row.decision_reason))
    || typeof row.consent_active !== 'boolean'
    || (row.consent_active ? !text(row.reviewer_id) || !row.expires_at || !Number.isFinite(Date.parse(row.expires_at))
      : row.reviewer_id !== null || row.expires_at !== null)) throw new Error('Invalid farmer record');
  return row;
}

type Exposure = { exposure_arm: 'B' | 'C'; exposure_ref: string };
export function reviewExtensionReport(scope: Scope, revision: number, verdict: Verdict, reason: string, exposure?: Exposure) {
  return submitExtension(scope, revision, { kind: 'review', verdict, reason, ...exposure });
}

export async function submitExtension(
  scope: Scope, revision: number, extension: FarmerAction | { kind: 'review'; verdict: Verdict; reason: string },
) {
  await submitExtensionReceipt(scope, revision, extension);
}

/** Owner withdrawal action: use the actual receipt revision to bound the subsequent read. */
export function withdrawExtensionConsent(scope: Scope, revision: number, reviewer_id: string) {
  return submitExtensionReceipt(scope, revision, { kind: 'consent', reviewer_id, purpose: 'impact_review', grant:false });
}

async function submitExtensionReceipt(
  { fieldId, seasonId, expectedAuthScope, signal }: Scope, revision: number,
  extension: FarmerAction | { kind: 'review'; verdict: Verdict; reason: string },
) {
  const eventId = crypto.randomUUID();
  const response = await kongApi.post('/api/v1/observations', {
    field_id: fieldId, season_id: seasonId, expected_revision: revision, event_id: eventId,
    extension,
  }, { expectedAuthScope, signal, headers: { 'Idempotency-Key': eventId } });
  // A withdrawal is accepted from an outdated page, so its receipt may be further on.
  const saved = response.data?.revision;
  const withdrawal = extension.kind === 'consent' && !extension.grant;
  if (response.data?.event_id !== eventId
    || !(withdrawal ? Number.isSafeInteger(saved) && saved > revision : saved === revision + 1)) {
    throw new Error('Missing extension receipt');
  }
  return saved as number;
}
