import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AlertSystemPage } from './AlertSystemPage';

const mocks = vi.hoisted(() => ({ evaluate: vi.fn(), runAll: vi.fn() }));
vi.mock('../hooks/useAuth', () => ({
  useAuthStore: (selector?: (x: unknown) => unknown) => {
    const state = { user: { id: 1, tenant_id: 'tenant-a', role: 'owner' } };
    return selector ? selector(state) : state;
  },
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({ options: [{ id: 'f1', name: 'حقل' }], fieldId: 'f1', setFieldId: vi.fn() }),
}));
vi.mock('../hooks/useApi', () => ({
  useAlerts: () => ({ data: [], isLoading: false, isError: false, refetch: vi.fn() }),
  useAcknowledgeAlert: () => ({ mutate: vi.fn(), isPending: false }),
  useEvaluateAlerts: () => ({ mutate: mocks.evaluate, isPending: false }),
  useRunAllAlerts: () => ({ mutate: mocks.runAll, isPending: false }),
}));

const answer = (fn: typeof mocks.evaluate, reply: unknown) =>
  fn.mockImplementation((_id: unknown, cb: { onSuccess: (r: unknown) => void }) => cb.onSuccess(reply));

beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

describe('what the evaluation did not look at', () => {
  const NORMAL = /ضمن الحدود الطبيعيّة/;
  const UNKNOWN = /إجهاد الغطاء النباتيّ لم يُفحَص/;
  const evaluate = (reply: unknown) => {
    answer(mocks.evaluate, reply);
    render(<AlertSystemPage />);
    fireEvent.click(screen.getByRole('button', { name: 'تقييم التنبيهات الآن' }));
  };

  it('does not call a field normal when its plants were not looked at', () => {
    evaluate({ created: [], skipped_existing: 0, not_evaluated: ['vegetation_stress'] });
    expect(screen.getByText(UNKNOWN)).toBeInTheDocument();
    expect(screen.queryByText(NORMAL)).not.toBeInTheDocument();
  });

  it('says so beside the alerts that were raised', () => {
    evaluate({ created: [{}], skipped_existing: 0, not_evaluated: ['vegetation_stress'] });
    expect(screen.getByText(/أُنشئ 1 تنبيه.*لم يُفحَص/)).toBeInTheDocument();
  });

  it.each([{ not_evaluated: [] }, {}])('calls it normal when everything was looked at %#', (extra) => {
    evaluate({ created: [], skipped_existing: 0, ...extra });
    expect(screen.getByText(NORMAL)).toBeInTheDocument();
    expect(screen.queryByText(UNKNOWN)).not.toBeInTheDocument();
  });

  it('counts such fields when all are evaluated', () => {
    answer(mocks.runAll, {
      fields_total: 4, fields_evaluated: 4, fields_failed: 0, created_total: 0, skipped_total: 0,
      fields_not_fully_evaluated: 3, per_field: [],
    });
    render(<AlertSystemPage />);
    fireEvent.click(screen.getByRole('button', { name: 'تشغيل تقييم التنبيهات لكلّ الحقول' }));
    expect(screen.getByText(/لم يُفحَص إجهاد الغطاء النباتيّ في 3 حقل/)).toBeInTheDocument();
  });
});

it('shows missing hazard evidence and the ages behind a partial field assessment', () => {
  answer(mocks.evaluate, {
    created: [], skipped_existing: 0, not_evaluated: ['drought_risk', 'flood_risk'],
    assessment: { freshness: { weather: { is_stale: true, age_seconds: 7200 }, soil: { used: false, age_seconds: 21600 } } },
  });
  render(<AlertSystemPage />);
  fireEvent.click(screen.getByRole('button', { name: 'تقييم التنبيهات الآن' }));
  const note = screen.getByText(/تعذّر تقييم خطر جفاف/);
  expect(note).toHaveTextContent('خطر السيول والغمر');
  expect(note).toHaveTextContent('2.0 ساعة');
  expect(note).toHaveTextContent('6.0 ساعة');
  expect(note).not.toHaveTextContent('ضمن الحدود');
});
