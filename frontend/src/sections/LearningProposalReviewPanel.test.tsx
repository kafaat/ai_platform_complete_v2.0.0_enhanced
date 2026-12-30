import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi, beforeEach } from 'vitest';
import LearningProposalReviewPanel from './LearningProposalReviewPanel';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), role: 'owner' }));
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => null, useAuthStore: () => 'token' }));
vi.mock('../lib/inspectionSession', () => ({
  assertInspectionSession: vi.fn(), inspectionScope: () => ({ scope: 't', session: ['t', 'user', api.role, 1], authScope: 'session' }),
}));
const proposal = { kind: 'model_promotion', proposal_id: 'm', season_id: 'spring', task: 'yield', digest: 'a'.repeat(64),
  status: 'review_ready', evidence: { pool_digest: 'b'.repeat(64) } };
const page = (...items: unknown[]) => ({ data: { tenant_id: 't', items, count: items.length, read_only: true } });
function open() {
  render(<QueryClientProvider client={new QueryClient()}><LearningProposalReviewPanel /></QueryClientProvider>);
}
beforeEach(() => { api.role = 'owner'; api.get.mockReset(); api.post.mockReset(); });
it('E04 after two reviewers collide, only the stored receipt and original reason appear', async () => {
  api.get.mockResolvedValueOnce(page(proposal)).mockResolvedValueOnce(page({
    ...proposal, status: 'rejected', reviewed_by: 'other', reviewed_at: '2026-12-01T00:00:00Z',
    review_receipt: { decision: 'reject', reason: 'دليل ناقص', event_id: 'evt', applied: false },
  })).mockResolvedValueOnce(page());
  api.post.mockRejectedValue({ response: { status: 409 } });
  open();
  fireEvent.click(screen.getByText('مراجعة مقترحات التعلّم'));
  fireEvent.change(await screen.findByLabelText(/قرار المراجع/), { target: { value: 'accept' } });
  fireEvent.change(screen.getByLabelText('سبب القرار'), { target: { value: 'سبب القبول' } });
  fireEvent.click(screen.getByText('تسجيل المراجعة'));
  await screen.findByText(/مرفوض · دليل ناقص/);
  await screen.findByText('لا توجد مقترحات معلّقة.');
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post).toHaveBeenCalledWith('/api/v1/learning/governed-proposals/model_promotion/m/review',
    { expected_digest: proposal.digest, reviewed_pool_digest: proposal.evidence.pool_digest, reason: 'سبب القبول', decision: 'accept' },
    { expectedAuthScope: 'session' });
  expect(api.get.mock.calls[1][1].params).toEqual({ kind: 'model_promotion', proposal_id: 'm' });
});
it('E04 the manager role cannot open or fetch the owner review queue', () => {
  api.role = 'manager';
  open();
  expect(screen.queryByText('مراجعة مقترحات التعلّم')).toBeNull();
  expect(api.get).not.toHaveBeenCalled();
});

it.each(['envelope', 'row'])('E04 rejects a mismatched tenant in the proposal %s', async where => {
  const response = page(where === 'row' ? { ...proposal, tenant_id: 'other' } : proposal);
  if (where === 'envelope') response.data.tenant_id = 'other';
  api.get.mockResolvedValueOnce(response);
  open();
  fireEvent.click(screen.getByText('مراجعة مقترحات التعلّم'));
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّرت قراءة قائمة المراجعة');
  expect(screen.queryByLabelText(/قرار المراجع/)).toBeNull();
  expect(api.post).not.toHaveBeenCalled();
});
