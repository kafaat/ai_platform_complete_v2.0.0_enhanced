// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, onlineManager, type UseQueryResult } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useEvaluateDispatch, useMeasureOutcome, useDispatchQueue, useDispatchDecisions, useDecisionLedger, useDecisionPolicies, useDecisionAgronomicEvidence, useDecisionReviewQueue, usePendingAgentApprovals, useReviewDecisionCandidate, useDecideAgentApproval } from './useApi';
import { useAuthStore } from './useAuth';

function setSession(tenant: string, token: string, account = 17, role = 'agronomist') {
  const user = { id: account, email: 'decision@example.test', role, tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}

const clients: QueryClient[] = [];
function setup() {
  setSession('tenant-a', 'test-credential-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {} });
  return { wrapper, client, get };
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach(client => client.clear());
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

const cases: { name: string; useRead: () => UseQueryResult<unknown>; endpoint: string }[] = [
  { name: 'dispatch queue', useRead: () => useDispatchQueue(), endpoint: '/api/v1/decision/dispatch/queue' },
  { name: 'dispatch decisions', useRead: () => useDispatchDecisions(), endpoint: '/api/v1/decision/dispatch/decisions' },
  { name: 'dispatch ledger', useRead: () => useDecisionLedger(), endpoint: '/api/v1/decision/ledger' },
  { name: 'dispatch policies', useRead: () => useDecisionPolicies(), endpoint: '/api/v1/decision/policies' },
  { name: 'review queue', useRead: () => useDecisionReviewQueue(), endpoint: '/api/v1/decisions/review-queue' },
  { name: 'agronomic evidence', useRead: () => useDecisionAgronomicEvidence('decision-1'), endpoint: '/api/v1/decisions/decision-1/agronomic-evidence' },
];
const boundReads = [...cases, { name: 'pending approvals', useRead: () => usePendingAgentApprovals(), endpoint: '/api/ai-agronomist/approvals/pending' }];

it.each(boundReads)('sends the $name read under the scope it was issued for, not the one stored when it leaves', async ({ useRead, endpoint }) => {
  const { wrapper, get } = setup();
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  // Only the stored tenant moves; the in-memory session, and so the hook, stays as it was.
  sessionStorage.setItem('sahool_tenant_id', 'tenant-b');
  await act(async () => { await result.current.refetch(); });
  expect(get.mock.calls.map(([url, config]) => [url, config?.expectedAuthScope])).toEqual(
    Array(2).fill([endpoint, JSON.stringify(['tenant-a', '17'])]));
});

it.each(cases)('scopes $name to tenant, account, role and login without retaining the previous result', async ({ useRead, endpoint }) => {
  const { wrapper, client, get } = setup();
  for (const marker of ['first', 'new-account', 'new-role', 'new-token', 'new-tenant']) {
    get.mockResolvedValueOnce({ data: { marker } });
  }
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'first' }));

  act(() => setSession('tenant-a', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-account' }));
  act(() => setSession('tenant-a', 'test-credential-b', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-role' }));
  act(() => setSession('tenant-a', 'test-credential-c', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-token' }));
  act(() => setSession('tenant-b', 'test-credential-d', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-tenant' }));

  expect(get.mock.calls.map(([url]) => url)).toEqual(Array(5).fill(endpoint));
  expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('test-credential');
  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  expect(result.current.data).toBeUndefined();
  expect(get).toHaveBeenCalledTimes(5);
});

it.each(cases)('binds each $name request to the session it was issued for', async ({ useRead }) => {
  const { wrapper, get } = setup();
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  act(() => setSession('tenant-b', 'test-credential-b', 18));
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get.mock.calls.map(([, config]) => config?.expectedAuthScope)).toEqual([
    JSON.stringify(['tenant-a', '17']), JSON.stringify(['tenant-b', '18']),
  ]);
});

it('sends no pending approvals request without a session, even on a manual refetch', async () => {
  const { wrapper, get } = setup();
  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  const { result } = renderHook(() => usePendingAgentApprovals(), { wrapper });
  expect(result.current.fetchStatus).toBe('idle');
  await act(async () => { await result.current.refetch(); });
  expect(get).not.toHaveBeenCalled();
  expect(result.current.data).toBeUndefined();
});

it('binds the pending agent approvals read to its session and sends nothing while disabled', async () => {
  const { wrapper, get } = setup();
  const { result } = renderHook(({ on }) => usePendingAgentApprovals(on), { wrapper, initialProps: { on: false } });
  expect(result.current.fetchStatus).toBe('idle');
  await act(async () => { await result.current.refetch(); });
  expect(get).not.toHaveBeenCalled();
  const live = renderHook(() => usePendingAgentApprovals(), { wrapper });
  await waitFor(() => expect(live.result.current.isSuccess).toBe(true));
  expect(get.mock.calls.map(([url, config]) => [url, config?.expectedAuthScope])).toEqual([
    ['/api/ai-agronomist/approvals/pending', JSON.stringify(['tenant-a', '17'])],
  ]);
});

it.each(cases)('cancels the old $name request on a same-tenant account switch', async ({ useRead }) => {
  const { wrapper, get } = setup();
  let resolveFirst!: (response: { data: { marker: string } }) => void;
  get.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
    .mockResolvedValueOnce({ data: { marker: 'new-account' } });
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  const signal = get.mock.calls[0]?.[1]?.signal;
  expect(signal?.aborted).toBe(false);
  act(() => setSession('tenant-a', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-account' }));
  expect(signal?.aborted).toBe(true);
  await act(async () => { resolveFirst({ data: { marker: 'previous-account' } }); });
  expect(result.current.data).toEqual({ marker: 'new-account' });
});

it.each(cases)('does not turn a $name owner error into empty evidence', async ({ useRead }) => {
  const { wrapper, get } = setup();
  get.mockRejectedValueOnce(new Error('503 owner unavailable'));
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.data).toBeUndefined();
});

it('does not fetch an unselected decision or a disabled review queue', () => {
  const { wrapper, get } = setup();
  const { result } = renderHook(() => [useDecisionAgronomicEvidence(null), useDecisionReviewQueue(false)], { wrapper });
  expect(result.current.map(q => q.fetchStatus)).toEqual(['idle', 'idle']);
  expect(get).not.toHaveBeenCalled();
});

const reviewInput = {
  decisionId: 'farm180-pivot-a', action: 'approve' as const, reason: 'synthetic review',
  candidateLineageId: 'lineage-a', decisionValueDigest: 'a'.repeat(64), idempotencyKey: 'synthetic-review-a',
};
const agentInput = {
  approval: { id: 'synthetic-agent-a', tenant_id: 'tenant-a', tool: 'irrigation' },
  decision: 'deny' as const, reason: 'synthetic refusal',
};
function useReviewCommands() {
  return { review: useReviewDecisionCandidate(), agent: useDecideAgentApproval() };
}

it('binds both owner review commands to the authenticated session without deferring offline', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { persisted: true } });
  const { result } = renderHook(useReviewCommands, { wrapper });
  const wasOnline = onlineManager.isOnline();
  try {
    onlineManager.setOnline(false);
    await act(async () => {
      await result.current.review.mutateAsync(reviewInput);
      await result.current.agent.mutateAsync(agentInput);
    });
  } finally { onlineManager.setOnline(wasOnline); }
  expect(post.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/decisions/farm180-pivot-a/review', '/api/ai-agronomist/approvals/deny',
  ]);
  expect(post.mock.calls[0]?.[1]).toMatchObject({
    expected_state: 'pending_approval', candidate_lineage_id: reviewInput.candidateLineageId,
    decision_value_digest: reviewInput.decisionValueDigest, idempotency_key: reviewInput.idempotencyKey,
  });
  for (const [, , config] of post.mock.calls) {
    expect(config?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
    expect(config?.signal?.aborted).toBe(false);
  }
});

it('refuses both review commands when the stored credential changes before dispatch', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  const { result } = renderHook(useReviewCommands, { wrapper });
  sessionStorage.setItem('sahool_access_token', 'other-test-credential');
  await act(async () => {
    await expect(result.current.review.mutateAsync(reviewInput)).rejects.toThrow('Decision review session changed');
    await expect(result.current.agent.mutateAsync(agentInput)).rejects.toThrow('Agent approval session changed');
  });
  expect(post).not.toHaveBeenCalled();
});

it('refuses both review commands when the stored account scope changes before dispatch', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  const { result } = renderHook(useReviewCommands, { wrapper });
  // Same credential, another stored tenant: only the scope comparison can notice.
  sessionStorage.setItem('sahool_tenant_id', 'tenant-b');
  await act(async () => {
    await expect(result.current.review.mutateAsync(reviewInput)).rejects.toThrow('Decision review session changed');
    await expect(result.current.agent.mutateAsync(agentInput)).rejects.toThrow('Agent approval session changed');
  });
  expect(post).not.toHaveBeenCalled();
});

it('aborts both in-flight reviews when only the in-memory credential changes', async () => {
  const { wrapper } = setup();
  const resolvers: ((value: { data: unknown }) => void)[] = [];
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() =>
    new Promise(resolve => { resolvers.push(resolve); }));
  const { result } = renderHook(useReviewCommands, { wrapper });
  let review!: Promise<unknown>;
  let agent!: Promise<unknown>;
  act(() => {
    review = result.current.review.mutateAsync(reviewInput);
    agent = result.current.agent.mutateAsync(agentInput);
  });
  const rejections = Promise.all([
    expect(review).rejects.toThrow('Decision review session changed'),
    expect(agent).rejects.toThrow('Agent approval session changed'),
  ]);
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  // The stored credential, tenant, account and role all stay as they were.
  act(() => useAuthStore.setState({ token: 'test-credential-b' }));
  expect(post.mock.calls.every(([, , config]) => config?.signal?.aborted === true)).toBe(true);
  await act(async () => {
    resolvers.forEach(resolve => resolve({ data: { persisted: true } }));
    await rejections;
  });
});

it('aborts both in-flight reviews and refuses late acknowledgments after switching accounts', async () => {
  const { wrapper } = setup();
  const resolvers: ((value: { data: unknown }) => void)[] = [];
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() =>
    new Promise(resolve => { resolvers.push(resolve); }));
  const { result } = renderHook(useReviewCommands, { wrapper });
  let review!: Promise<unknown>;
  let agent!: Promise<unknown>;
  act(() => {
    review = result.current.review.mutateAsync(reviewInput);
    agent = result.current.agent.mutateAsync(agentInput);
  });
  const rejections = Promise.all([
    expect(review).rejects.toThrow('Decision review session changed'),
    expect(agent).rejects.toThrow('Agent approval session changed'),
  ]);
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  act(() => setSession('tenant-a', 'test-credential-b', 18, 'owner'));
  expect(post.mock.calls.every(([, , config]) => config?.signal?.aborted === true)).toBe(true);
  await act(async () => {
    resolvers.forEach(resolve => resolve({ data: { persisted: true } }));
    await rejections;
  });
});

it.each([useDispatchQueue, useDispatchDecisions, useDecisionLedger, useDecisionPolicies])(
  'disables a historical read without exposing cached data or allowing manual refresh %s',
  async (useHistory) => {
    const { wrapper, get } = setup();
    get.mockResolvedValueOnce({ data: { marker: 'history' } });
    const { result, rerender } = renderHook(
      (enabled: boolean): UseQueryResult<unknown> => useHistory(enabled),
      { wrapper, initialProps: true },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    rerender(false);
    expect(result.current.data).toBeUndefined();
    await act(async () => { await result.current.refetch(); });
    expect(get).toHaveBeenCalledTimes(1);
  },
);

function useRuntimeCommands() {
  return { preview: useEvaluateDispatch(), measure: useMeasureOutcome() };
}
const preview = { recommendation_id: 'r1', action_type: 'irrigation', risk_level: 'LOW' };
const measure = { decision_id: 'd1', planned: {}, actual: {} };

it('blocks both runtime commands if stored tenant changes before sending', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  const { result } = renderHook(useRuntimeCommands, { wrapper });
  sessionStorage.setItem('sahool_tenant_id', 'tenant-b');
  await act(async () => {
    await expect(result.current.preview.mutateAsync(preview)).rejects.toThrow('Dispatch preview session changed');
    await expect(result.current.measure.mutateAsync(measure)).rejects.toThrow('Outcome measurement session changed');
  });
  expect(post).not.toHaveBeenCalled();
});

it('binds both runtime commands to the active tenant and account', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  const { result } = renderHook(useRuntimeCommands, { wrapper });
  await act(async () => {
    await result.current.preview.mutateAsync(preview);
    await result.current.measure.mutateAsync(measure);
  });
  expect(post.mock.calls.map(([url, , config]) => [url, config?.expectedAuthScope])).toEqual([
    ['/api/v1/decision/dispatch/evaluate', JSON.stringify(['tenant-a', '17'])],
    ['/api/v1/outcome/measure', JSON.stringify(['tenant-a', '17'])],
  ]);
});
