import { getAuthScope } from '../../lib/authStorage';
import { kongApi } from './client';

export type ProposalKind = 'model_promotion' | 'irrigation';
export type PendingStatus = 'review_ready' | 'monitor' | 'blocked';
export interface ProposalSummary {
  kind: ProposalKind;
  status: PendingStatus;
  reference: string;
  created: string;
  digest: string;
  pool: string | null;
  outcomes: number | null;
  independentUnits: number | null;
  changes: number | null;
}
export const proposalLimit = 50;
export type ProposalList =
  | { state: 'available'; items: ProposalSummary[] }
  | { state: 'denied' | 'unavailable' | 'unverified' };

export interface ProposalScope {
  tenant: string;
  actor: string;
  authScope: string;
}
const count = (value: unknown) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
function matchesSession(scope: ProposalScope, signal: AbortSignal) {
  return !signal.aborted && scope.authScope === JSON.stringify([scope.tenant, scope.actor]) &&
    getAuthScope() === scope.authScope;
}

function validReference(kind: ProposalKind, id: unknown) {
  if (typeof id !== 'string') return false;
  if (kind === 'model_promotion') return /^gmp_[A-Za-z0-9_-]{1,124}$/.test(id);
  return kind === 'irrigation' && /^ilp_[A-Za-z0-9_-]{1,124}$/.test(id);
}

// Keep only displayable counts and revision identifiers in the query cache.
// Evidence rows, parameter values, reviewer details and errors stay out of it.
export async function readGovernedProposals(scope: ProposalScope, signal: AbortSignal): Promise<ProposalList> {
  if (!matchesSession(scope, signal)) return { state: 'denied' };
  try {
    const { data, status } = await kongApi.get('/api/v1/learning/governed-proposals', {
      expectedAuthScope: scope.authScope, signal, params: { limit: proposalLimit },
      validateStatus: code => [200, 401, 403, 503].includes(code),
    });
    if (!matchesSession(scope, signal) || status === 401 || status === 403) return { state: 'denied' };
    if (status !== 200) return { state: 'unavailable' };
    if (data?.read_only !== true || !Array.isArray(data.items) || data.count !== data.items.length ||
        data.count > proposalLimit || data.tenant_id !== scope.tenant) return { state: 'unverified' };
    const seen = new Set<string>();
    const items: ProposalSummary[] = [];
    for (const row of data.items) {
      const model = row?.kind === 'model_promotion';
      const pool = row?.evidence?.pool_digest ?? null;
      if (!row || (row.tenant_id !== undefined && row.tenant_id !== scope.tenant) ||
          !validReference(row.kind, row.proposal_id) || !digest(row.digest) ||
          row.review_required !== true || row.reviewed_by !== null || row.reviewed_at !== null ||
          !['blocked', 'monitor', 'review_ready'].includes(row.status) ||
          (model ? row.auto_promote : row.auto_adjust) !== false ||
          row.auto_promote === true || row.auto_adjust === true ||
          (pool !== null && (!model || !digest(pool))) ||
          (model && row.task === 'yield_forecast_calibration' && pool === null) ||
          typeof row.created_at !== 'string' || !Number.isFinite(Date.parse(row.created_at))) {
        return { state: 'unverified' };
      }
      if (seen.has(row.proposal_id)) return { state: 'unverified' };
      seen.add(row.proposal_id);
      items.push({
        kind: row.kind, reference: row.proposal_id, status: row.status,
        created: new Date(row.created_at).toISOString(), digest: row.digest, pool,
        outcomes: model ? count(row.evidence?.outcome_count) : null,
        independentUnits: model ? count(row.evidence?.independent_units) : null,
        changes: !model && Array.isArray(row.proposed_parameter_changes) ? row.proposed_parameter_changes.length : null,
      });
    }
    return { state: 'available', items };
  } catch {
    return { state: 'unavailable' };
  }
}

export type ReviewDecision = 'accept' | 'reject';
export type ReviewResult = 'recorded' | 'replay' | 'denied' | 'stale' | 'invalid' | 'unconfirmed' | 'unavailable';

export async function recordProposalReview(
  scope: ProposalScope, proposal: ProposalSummary, decision: ReviewDecision, reason: string, signal: AbortSignal,
): Promise<ReviewResult> {
  const { kind, reference, status, pool } = proposal;
  const note = reason.trim();
  if (!validReference(kind, reference) || !digest(proposal.digest) || !note || note.length > 2000 ||
      !['accept', 'reject'].includes(decision) || (decision === 'accept' && status !== 'review_ready')) return 'invalid';
  const latest = await readGovernedProposals(scope, signal);
  if (latest.state !== 'available') return latest.state === 'denied' ? 'denied' : 'unavailable';
  const fresh = latest.items.find(item => item.kind === kind && item.reference === reference);
  if (!fresh || fresh.digest !== proposal.digest || fresh.status !== status || fresh.pool !== pool ||
      fresh.created !== proposal.created) return 'stale';
  if (!matchesSession(scope, signal)) return 'denied';
  try {
    const { status: code, data } = await kongApi.post(
      `/api/v1/learning/governed-proposals/${kind}/${encodeURIComponent(reference)}/review`,
      { decision, reason: note, reviewed_proposal_digest: proposal.digest, ...(pool ? { reviewed_pool_digest: pool } : {}) },
      { expectedAuthScope: scope.authScope, signal, validateStatus: s => [200, 401, 403, 404, 409, 422].includes(s) },
    );
    if (!matchesSession(scope, signal) || code === 401 || code === 403) return 'denied';
    if (code === 404 || code === 409) return 'stale';
    if (code === 422) return 'invalid';
    if (code !== 200 || data?.tenant_id !== scope.tenant || data.kind !== kind || data.proposal_id !== reference ||
        data.decision !== decision || data.status !== (decision === 'accept' ? 'approved' : 'rejected') ||
        data.applied !== false || data.digest !== proposal.digest ||
        (kind === 'model_promotion' ? data.auto_promote : data.auto_adjust) !== false ||
        typeof data.reviewed_at !== 'string' || !Number.isFinite(Date.parse(data.reviewed_at))) return 'unconfirmed';
    if (data.idempotent_replay === true) return 'replay';
    return data.idempotent_replay === false && data.reviewed_by === scope.actor && data.reason === note
      ? 'recorded' : 'unconfirmed';
  } catch {
    // A timeout may follow commit. The next step is always an explicit read, never a retry.
    return 'unconfirmed';
  }
}
