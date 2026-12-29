import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { PlanActions } from './PlanActions';
import type { PlanHistory } from '../../services/api/decisionPlanHistory';

const api = vi.hoisted(() => ({ post: vi.fn(), reload: vi.fn(), role: 'manager' }));
vi.mock('../../services/api/client', () => ({ kongApi: api }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: () => '["t","u"]' }));
vi.mock('../../hooks/useAuth', () => ({
  useAuthStore: Object.assign(() => 'token', { getState: () => ({
    token: 'token', tenantId: 't', isAuthenticated: true, user: { id: 'u', role: api.role },
  }) }),
  useAuthSessionQueryIdentity: () => ['t','u',api.role,1],
}));

const plan: PlanHistory = {
  execution_plan_id: 'p', decision_id: 'd', review_id: 'r', candidate_lineage_id: 'l',
  operation_type: 'irrigation', plan_state: 'planned', planned_end: null, expired: false,
  decision_value_digest: 'd'.repeat(64), plan_digest: 'a'.repeat(64), authorization: null,
  dispatch_evidence: { policy_version: 'v1', weather_snapshot_id: 'wx', resource_snapshot_id: 'res',
    valid_until: '2099-01-01T00:00:00Z' },
};
beforeEach(() => { vi.clearAllMocks(); api.role = 'manager'; });
const show = (p: PlanHistory, reviewer = 'reviewer') =>
  render(<PlanActions plan={p} reviewer={reviewer} reload={api.reload} />);

it('E01 write binds the saved evidence and reloads on reply loss without executing', async () => {
  api.post.mockRejectedValueOnce(new Error('timeout'));
  show(plan);
  fireEvent.click(screen.getByText('حفظ التفويض فقط'));
  await waitFor(() => expect(api.reload).toHaveBeenCalledTimes(1));
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post).toHaveBeenCalledWith('/api/v1/execution-plans/p/authorize-dispatch',
    expect.objectContaining({ expected_plan_digest: plan.plan_digest, policy_version: 'v1', weather_snapshot_id: 'wx' }),
    { expectedAuthScope: '["t","u"]' });
});

it.each(['same actor','viewer','expired'])('E01 write blocked for %s', kind => {
  if (kind === 'viewer') api.role = 'viewer';
  show({ ...plan, expired: kind === 'expired' }, kind === 'same actor' ? 'u' : 'r');
  expect(screen.queryByRole('button')).toBeNull();
});
