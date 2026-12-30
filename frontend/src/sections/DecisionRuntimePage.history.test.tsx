import { it, expect, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import DecisionRuntimePage from './DecisionRuntimePage';

const auth = vi.hoisted(() => ({ revision: 1 as number | null }));
vi.mock('../hooks/useAuth', () => ({
  useAuthSessionQueryIdentity: () => auth.revision ? ['farm-a', 1, 'owner', auth.revision] : null,
}));

const decisions = vi.hoisted(() => ({ isPending: false, fetchStatus: 'idle', data: { decisions: [] } }));
const queue = vi.hoisted(() => ({ count: 1, legacy_writes_retired: true,
  queued: [{ decision_id: 'old', action_type: 'old-task', field_id: 'field' }] }));
vi.mock('../hooks/useApi', () => ({
  useDispatchQueue: () => ({ data: queue, isSuccess: true }), useDispatchDecisions: () => decisions,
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

it('clears a measurement draft on session renewal and hides history after logout', () => {
  const page = render(<DecisionRuntimePage />);
  const draft = () => screen.getByPlaceholderText(/معرّف القرار/);
  try {
    fireEvent.change(draft(), { target: { value: 'private-decision' } });
    expect(draft()).toHaveValue('private-decision');
    auth.revision = 2;
    page.rerender(<DecisionRuntimePage />);
    expect(draft()).toHaveValue('');
    auth.revision = null;
    page.rerender(<DecisionRuntimePage />);
    expect(screen.queryByTestId('decision-runtime')).toBeNull();
  } finally {
    auth.revision = 1;
    page.unmount();
  }
});

it('reports an unverified session instead of an empty history and hides the outcome form', () => {
  decisions.isPending = true;
  try {
    render(<DecisionRuntimePage />);
    expect(screen.getByRole('status')).toHaveTextContent('تعذّر التحقق من جلسة قراءة القرارات');
    expect(screen.queryByText('old-task')).toBeNull();
    expect(screen.queryByText(/لا قرارات توزيع/)).toBeNull();
    expect(screen.queryByPlaceholderText(/معرّف القرار/)).toBeNull();
  } finally {
    decisions.isPending = false;
  }
});
