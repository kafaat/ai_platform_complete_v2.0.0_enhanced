// Without area and income the server takes the farm for a small holding, so text it could not
// read must not look like a box left empty.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const candidate = vi.hoisted(() => ({ mutate: vi.fn(), data: undefined as unknown }));
const econ = vi.hoisted(() => ({ mutate: vi.fn(), reset: vi.fn() }));
vi.mock('../ds', () => ({ T: {} }));
vi.mock('../../services/api', () => ({ kongApi: {} }));
vi.mock('../../lib/inspectionSession', () => ({ assertInspectionSession: vi.fn() }));
vi.mock('../../hooks/useRecommendationsLifecycle', () => ({
  isRecommendationsDisabled: () => false,
  useRecommendationEngines: () => ({ data: { engines: [{
    id: 'salinity_caution', category: 'irrigation', name_ar: 'تنبيه الملوحة',
    required_inputs: [], any_input: ['salinity_class', 'critical_ece'],
  }] } }),
  useCapacityProfiles: () => ({ data: undefined }),
  useGenerateCandidates: () => candidate,
  useRecordRecommendationOutcome: () => ({ mutate: vi.fn() }),
  useEconomicAdaptation: () => econ,
}));
vi.mock('../../lib/recommendationsLifecycle', async original => ({
  ...(await original<typeof import('../../lib/recommendationsLifecycle')>()),
  validateCandidateDrafts: () => null,
}));

import RecommendationsLifecyclePanel from './RecommendationsLifecyclePanel';

const AREA = /المساحة \(هكتار\)/;
const INCOME = /الدخل السنويّ/;
const type = (box: RegExp, text: string) =>
  fireEvent.change(screen.getByPlaceholderText(box), { target: { value: text } });
const press = () => fireEvent.click(screen.getByRole('button', { name: 'كيّف الخيارات' }));

beforeEach(() => {
  candidate.data = undefined;
  econ.mutate.mockReset();
  econ.reset.mockReset();
});
afterEach(cleanup);

it.each([['50', '٥٠٠', 50, 500], ['', '', null, null], ['٥٠', ' ', 50, null]])(
  'sends what was typed: %j and %j', (area, income, areaHa, annualRevenueUsd) => {
    render(<RecommendationsLifecyclePanel />);
    type(AREA, area); type(INCOME, income);
    press();
    expect(econ.mutate).toHaveBeenCalledWith(expect.objectContaining({ areaHa, annualRevenueUsd }));
    expect(screen.queryByRole('alert')).toBeNull();
  });

it.each([[AREA, 'المساحة'], [INCOME, 'الدخل السنويّ']])('refuses text it cannot read: %s', (box, name) => {
  render(<RecommendationsLifecyclePanel />);
  type(box, '50x');
  press();
  expect(econ.mutate).not.toHaveBeenCalled();
  expect(econ.reset).toHaveBeenCalled(); // the earlier answer was for other numbers
  expect(screen.getByRole('alert').textContent).toBe(`${name}: «50x» ليس رقمًا مقروءًا.`);
  type(box, '50');
  press();
  expect(econ.mutate).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('labels alternatives separately from mandatory inputs', () => {
  render(<RecommendationsLifecyclePanel />);
  expect(screen.getByText(/أحد المدخلات المطلوبة.*salinity_class أو critical_ece/)).toBeVisible();
});

it('never promotes an unverified client option even against a stale response', () => {
  candidate.data = {
    total_candidates: 1,
    candidates: [{ crop_id: 'test', name_ar: 'تجربة', rank: 1, score: 1, is_suited: true, highlighted: true, flags_ar: [] }],
  };
  render(<RecommendationsLifecyclePanel />);
  expect(screen.getByText(/تجربة/)).toBeTruthy();
  expect(screen.queryByText('ضمن المُقترَح')).toBeNull();
  expect(screen.getByText(/مقارنة افتراضيّة/)).toBeTruthy();
});
