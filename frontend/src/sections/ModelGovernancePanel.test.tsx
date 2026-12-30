import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import ModelGovernancePanel, { registryStatus } from './ModelGovernancePanel';
import type { ModelRecord } from '../services/api/modelGovernance';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), role: 'owner' }));
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../lib/authStorage', () => ({ getAuthScope: () => '["t","u"]' }));
vi.mock('../hooks/useAuth', () => ({
  useAuthStore: Object.assign(() => 'token', { getState: () => ({
    token: 'token', tenantId: 't', isAuthenticated: true, user: { id: 'u', role: api.role },
  }) }),
  useAuthSessionQueryIdentity: () => ['t','u',api.role,1],
}));
const digest = 'a'.repeat(64);
const evaluation = { dataset_fingerprint: digest, dataset_count: 1, evaluator_version: 'v1',
  baseline_metrics: { mae: 2 }, candidate_metrics: { mae: 1 }, candidate_artifact_digest: 'b'.repeat(64),
  candidate_artifact_uri: 'test/new', artifact_format: 'fixture' };
const saved = { ...evaluation, evaluation_run_id: 'eval', promotion_decision_id: 'promo',
  decision_state: 'promotion_eligible', policy_version: 'p', activation_request_id: 'ar',
  requested_by: 'other', target_environment: 'staging', decision_reason: null, activation_review_id: null,
  review_decision: null, activation_command_id: null, activation_receipt_id: null, activation_state: null,
  rollback_command_id: null, rollback_receipt_id: null, rollback_state: null };
const packet = { tenant_id: 't', authoritative: true, persisted: true, read_only: true, count: 1,
  items: [{ learning_attribution_id: 'la', outcome_id: 'outcome', evidence_snapshot_id: 'snap' }],
  model_id: 'model', dataset_fingerprint: digest, feature_set_id: null, model_history: [saved],
  owner_release: { owner_reference: 'release', feature_set_id: null, evaluation, target_environment: 'staging',
    registry_alias: 'test', previous_artifact_digest: 'c'.repeat(64), previous_artifact_uri: 'test/old',
    holdout: { tested_independent_fields: 2, tested_independent_seasons: 2 },
    policy: { policy_version: 'p', primary_metric: 'mae', guardrail_metrics: [], lower_is_better: true,
      min_improvement: 1, max_regression: 0 } } };

beforeEach(() => { vi.clearAllMocks(); api.role = 'owner'; });
function show(data: unknown) {
  api.get.mockResolvedValue({ data });
  render(<QueryClientProvider client={new QueryClient()}><ModelGovernancePanel /></QueryClientProvider>);
  fireEvent.change(screen.getByLabelText('معرّف النموذج'), { target: { value: 'model' } });
  fireEvent.click(screen.getByText('قراءة مجموعة المعايرة وتحديث السجل'));
}

it.each(['fingerprint', 'absent'])('E05 refuses missing or stale owner authority %s', async mode => {
  show(mode === 'absent' ? { ...packet, owner_release: null } : { ...packet, dataset_fingerprint: '0'.repeat(64) });
  await screen.findByText(/الكتابة متوقفة/);
  expect(screen.queryByText(/اعتماد الطلب وإحالته/)).toBeNull();
});

it('E05 separates the requester from the reviewer', async () => {
  show({ ...packet, model_history: [{ ...saved, requested_by: 'u' }] });
  await screen.findByText(/مالك آخر/);
  expect(screen.queryByText('رفض الطلب')).toBeNull();
});

it('E05 a lost approval reply recovers waiting status and never calls the worker', async () => {
  show(packet);
  const queued = { ...saved, activation_review_id: 'review', review_decision: 'approved', activation_command_id: 'cmd' };
  fireEvent.change(await screen.findByLabelText('سبب قرار المراجعة'), { target: { value: 'checked' } });
  api.get.mockResolvedValue({ data: { ...packet, model_history: [queued] } });
  api.post.mockRejectedValueOnce(new Error('lost'));
  fireEvent.click(screen.getByText('اعتماد الطلب وإحالته للعامل'));
  await screen.findByText('بانتظار إيصال العامل');
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post.mock.calls[0][0]).toBe('/api/v1/learning/activation-requests/ar/review');
  expect(api.post.mock.calls[0][1].metadata).toEqual({
    expected_candidate_digest: evaluation.candidate_artifact_digest, expected_target_environment: 'staging',
  });
  expect(screen.queryByText('تفعيل موثّق بإيصال')).toBeNull();
  const active: ModelRecord = { ...queued, activation_receipt_id: 'receipt', activation_state: 'activated' };
  expect(registryStatus(active)).toBe('تفعيل موثّق بإيصال');
  expect(registryStatus({ ...active, rollback_command_id: 'undo', rollback_state: 'rolled_back' }))
    .toBe('بانتظار إيصال التراجع');
});

it.each(['evaluation','promotion','request'])('E05 posts the owner stage then rereads %s', async stage => {
  const initial = stage === 'evaluation' ? [] : [{ ...saved, activation_request_id: null,
    promotion_decision_id: stage === 'promotion' ? null : 'promo' }];
  show({ ...packet, model_history: initial });
  const action = stage === 'evaluation' ? /تسجيل تقييم المالك/ : stage === 'promotion' ? /تطبيق سياسة الترقية/ : /طلب التفعيل في/;
  fireEvent.click(await screen.findByText(action));
  await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2));
  expect(api.post).toHaveBeenCalledTimes(1);
  const [url, body] = api.post.mock.calls[0];
  expect(url).toMatch(/evaluation-runs|promotion-decisions|activation-requests/);
  if (stage === 'promotion') expect(body).toMatchObject(packet.owner_release.policy);
  if (stage !== 'evaluation') expect(body.metadata.expected_candidate_digest).toBe(evaluation.candidate_artifact_digest);
});
