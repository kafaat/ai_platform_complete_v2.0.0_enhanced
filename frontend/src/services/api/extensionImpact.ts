import { kongApi } from './client';

export const metricKeys = [
  'yield_kg_ha', 'withdrawal_m3_ha', 'pumping_kwh_ha', 'kg_per_m3',
  'kg_per_kwh', 'kwh_per_m3', 'margin_per_ha', 'pumping_kg_co2e_ha',
] as const;
export type Metric = typeof metricKeys[number];
export const periods = [
  'baseline', 'current', 'change', 'control_baseline', 'control', 'control_change', 'difference_in_differences',
] as const;
export type Impact = {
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
  field_id: string;
  season_id: string;
  revision: number;
  review_status: 'unregistered' | 'pending' | Verdict;
  advisory_only: true;
  consent_active: boolean;
  can_review: boolean;
  /** Visible only to the owner or enrolled farmer (server permission). */
  reviewer_id?: string | null;
  expires_at?: string | null;
  impact: Impact | null;
  /** False once the stored comparison no longer matches the records it was made from. */
  impact_evidence_current: boolean | null;
  events: Array<{ revision: number; kind: string; recorded_at: string; event_id: string }>;
};

type Scope = { fieldId: string; seasonId: string; expectedAuthScope: string; signal: AbortSignal };

function validImpact(impact: Impact): boolean {
  return impact?.causal_claim === false && impact.evidence_status === 'reported'
    && impact.promotion_signal === false && impact.savings_claim?.status === 'not_established'
    && impact.emissions_scope === 'estimated_grid_pumping_electricity_only'
    && Number.isSafeInteger(impact.matched_pairs) && impact.matched_pairs > 0
    && Number.isSafeInteger(impact.trial_min_replications) && impact.trial_min_replications > 0
    && ['partial', 'complete'].includes(impact.status)
    && (impact.currency === null || typeof impact.currency === 'string' && /^[A-Z]{3}$/.test(impact.currency))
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

export function reviewExtensionReport(scope: Scope, revision: number, verdict: Verdict, reason: string) {
  return submitExtension(scope, revision, { kind: 'review', verdict, reason });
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
