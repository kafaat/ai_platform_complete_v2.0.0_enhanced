import { kongApi } from './client';
import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';

export interface Proposal {
  proposal_id: string; kind: 'irrigation' | 'model_promotion'; digest: string;
  tenant_id?: string; season_id: string; field_id?: string; task?: string; status: string;
  evidence?: { pool_digest?: string }; source_lineage?: unknown; proposed_parameter_changes?: unknown;
  reviewed_at?: string; reviewed_by?: string;
  review_receipt?: { event_id: string; decision: 'accept' | 'reject'; reason: string; applied: false } | null;
}
export type Review = 'accept' | 'reject';
const digest = (s: unknown) => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s);

export async function readProposals(context: InspectionScope, target?: Proposal): Promise<Proposal[]> {
  assertInspectionSession(context);
  const { data } = await kongApi.get('/api/v1/learning/governed-proposals', {
    expectedAuthScope: context.authScope,
    params: target ? { kind: target.kind, proposal_id: target.proposal_id } : { limit: 100 },
  });
  assertInspectionSession(context);
  if (!context.scope || data?.tenant_id !== context.scope || data.read_only !== true ||
      !Array.isArray(data.items) || data.count !== data.items.length || data.count > 100 ||
      data.items.some((p: Proposal) => !p?.proposal_id || !p.season_id || !digest(p.digest) ||
        (p.tenant_id !== undefined && p.tenant_id !== context.scope) ||
        !['model_promotion', 'irrigation'].includes(p.kind) ||
        (!target && (p.status === 'approved' || p.status === 'rejected' || p.reviewed_by || p.reviewed_at)) ||
        !['monitor', 'blocked', 'review_ready', 'approved', 'rejected'].includes(p.status))) {
    throw new Error('invalid_proposal_read');
  }
  if (target && (data.items.length !== 1 || data.items[0].proposal_id !== target.proposal_id ||
      data.items[0].kind !== target.kind || data.items[0].digest !== target.digest ||
      data.items[0].field_id !== target.field_id || data.items[0].season_id !== target.season_id ||
      data.items[0].evidence?.pool_digest !== target.evidence?.pool_digest)) {
    throw new Error('proposal_changed');
  }
  return data.items;
}

export async function reviewProposal(context: InspectionScope, proposal: Proposal, decision: Review, reason: string) {
  assertInspectionSession(context);
  const pool = proposal.evidence?.pool_digest;
  if (!context.scope || (proposal.tenant_id !== undefined && proposal.tenant_id !== context.scope) ||
      !reason.trim() || !digest(proposal.digest) || (decision === 'accept' &&
      (proposal.status !== 'review_ready' || (pool != null && !digest(pool))))) throw new Error('review_incomplete');
  const { data } = await kongApi.post(
    `/api/v1/learning/governed-proposals/${proposal.kind}/${encodeURIComponent(proposal.proposal_id)}/review`,
    { decision, reason: reason.trim(), expected_digest: proposal.digest,
      ...(decision === 'accept' && pool != null ? { reviewed_pool_digest: pool } : {}) },
    { expectedAuthScope: context.authScope },
  );
  assertInspectionSession(context);
  if (data?.tenant_id !== context.scope || data.applied !== false || data.proposal_id !== proposal.proposal_id || data.kind !== proposal.kind ||
      data.digest !== proposal.digest || data.decision !== decision) throw new Error('review_not_confirmed');
}
