// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import PlantingAdvisorCard from './PlantingAdvisorCard';

const mocks = vi.hoisted(() => ({
  rotation: vi.fn(),
  planting: vi.fn(),
  operations: vi.fn(),
  farms: vi.fn(),
}));
vi.mock('../../hooks/useApi', () => ({
  useRotationSuggest: mocks.rotation,
  usePlantingCheck: mocks.planting,
  useCropOperationsCalendar: mocks.operations,
  useFarms: mocks.farms,
}));
vi.mock('../ds', () => ({ T: {} }));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function setup() {
  mocks.farms.mockReturnValue({ data: [] });
  mocks.operations.mockReturnValue({ data: {} });
  mocks.rotation.mockReturnValue({ data: {
    supported: true,
    previous_crop_id: 'lentil',
    ranked: [{
      candidate_crop: 'القمح', candidate_crop_id: 'wheat', rating: 'good',
      rating_ar: 'تعاقب جيد', reasons_ar: ['تعاقب جذور'],
    }],
  } });
  mocks.planting.mockReturnValue({ data: { supported: false, message_ar: 'لا تقويم متاح' } });
}

it('uses stable ids, keeps the selected candidate across date changes and resets for another field', () => {
  setup();
  const view = render(<PlantingAdvisorCard fieldId="a" cropLabel="عدس" todayIso="2026-11-01" />);
  fireEvent.click(screen.getByRole('button', { name: 'القمح' }));
  expect(mocks.planting).toHaveBeenLastCalledWith('wheat', 11);
  expect(mocks.operations).toHaveBeenLastCalledWith('wheat', true);
  expect(screen.getByText('لا تقويم متاح')).toBeTruthy();
  fireEvent.change(screen.getByLabelText('تاريخ الزراعة المقترح'), { target: { value: '2027-01-03' } });
  expect(mocks.planting).toHaveBeenLastCalledWith('wheat', 1);
  view.rerender(<PlantingAdvisorCard fieldId="b" cropLabel="عدس" todayIso="2026-11-01" />);
  expect(screen.queryByText('لا تقويم متاح')).toBeNull();
  expect(mocks.planting).toHaveBeenLastCalledWith(null, 11);
  expect(mocks.operations).toHaveBeenLastCalledWith('lentil', true);
});

it('does not silently use the device month when farm context is missing', () => {
  setup();
  render(<PlantingAdvisorCard fieldId="a" cropLabel="عدس" />);
  fireEvent.click(screen.getByRole('button', { name: 'القمح' }));
  expect(mocks.planting).toHaveBeenLastCalledWith('wheat', null);
  expect(screen.getByText(/اختر تاريخ الزراعة/)).toBeTruthy();
});

it('shows transient errors separately from unsupported crops and discards stale results', () => {
  setup();
  mocks.planting.mockReturnValue({ isError: true, data: { supported: true, status_ar: 'مثالي' } });
  render(<PlantingAdvisorCard fieldId="a" cropLabel="عدس" todayIso="2026-11-01" />);
  fireEvent.click(screen.getByRole('button', { name: 'القمح' }));
  expect(screen.queryByText('مثالي')).toBeNull();
  expect(screen.getByText(/تعذّر فحص/)).toBeTruthy();
});
