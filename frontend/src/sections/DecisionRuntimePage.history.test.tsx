import { it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import DecisionRuntimePage from './DecisionRuntimePage';

const queue = vi.hoisted(() => ({ count: 1, legacy_writes_retired: true,
  queued: [{ decision_id: 'old', action_type: 'old-task', field_id: 'field' }] }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['tenant', 'actor', 'manager', 1] }));
vi.mock('../hooks/useApi', () => ({
  useDispatchQueue: () => ({ data: queue, isSuccess: true }), useDispatchDecisions: () => ({ data: { decisions: [] } }),
  useDecisionLedger: () => ({ data: { ledger: [] } }), useDecisionPolicies: () => ({}), useMeasureOutcome: () => ({}),
}));
vi.mock('../components/decision/DecisionInsightPanel', () => ({ default: () => null }));
vi.mock('../components/decision/DecisionDeepPanel', () => ({ default: () => null }));
vi.mock('../components/decision/RecommendationsLifecyclePanel', () => ({ default: () => null }));
vi.mock('../components/decision/DispatchReviewPanel', () => ({ default: () => null }));
it('E03 legacy rows remain readable without a device or consumption action', () => {
  render(<DecisionRuntimePage />);
  const section = screen.getByText(/سجلّ طابور الإشعارات البشرية السابق/).closest('section')!;
  expect(within(section).getByText('old-task')).toBeTruthy();
  const notice = within(section).getByText(/توقّفت الكتابة والاستهلاك/);
  expect(notice).toHaveTextContent('هذه بيانات تاريخية فقط');
  expect(notice).toHaveTextContent('لا يثبت تسليمه ولا إرسال أمر لجهاز');
  expect(within(section).queryByRole('button')).toBeNull();
});
