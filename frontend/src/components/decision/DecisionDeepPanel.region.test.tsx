import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', () => ({ kongApi: { get, post: vi.fn() } }));
vi.mock('../../hooks/useSelectedField', () => ({
  useSelectedField: () => ({ options: [], fieldId: '', setFieldId: vi.fn() }),
}));
vi.mock('../ds', () => ({ T: { line: '#fff', muted: '#ccc', ink: '#fff', faint: '#aaa' } }));

import DecisionDeepPanel from './DecisionDeepPanel';

afterEach(() => { cleanup(); get.mockReset(); });

it('shows district names from a map and lets the farmer clarify elevation', async () => {
  get.mockImplementation(async (url: string, opts: { params: { elevation_m?: number } }) => {
    if (!url.endsWith('/for-location')) return { data: {} };
    if (opts.params.elevation_m === 30) return {
      data: {
        supported: true,
        location_warning_ar: 'تصنيف تقريبي',
        orchard_note_ar: 'تحقّق من برودة الموقع',
        suited_crops_ar: ['السمسم'],
      },
    };
    return {
      data: {
        supported: false,
        needs_clarification_ar: 'حدّد المديرية',
        example_districts_ar: { عبس: 'tihama', ميدي: 'tihama' },
      },
    };
  });

  render(
    <QueryClientProvider client={new QueryClient()}>
      <DecisionDeepPanel />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByPlaceholderText('محافظة/مديريّة'), { target: { value: 'حجة' } });
  const ask = screen.getByRole('button', { name: 'اطلب القرار' });
  fireEvent.click(ask);
  expect(await screen.findByText(/عبس، ميدي/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText('ارتفاع الحقل بالمتر'), { target: { value: '30' } });
  fireEvent.click(ask);
  expect(await screen.findByText('تصنيف تقريبي')).toBeTruthy();
  expect(screen.getByText('تحقّق من برودة الموقع')).toBeTruthy();
  expect(screen.getByText(/مرشّحات إقليمية.*السمسم/)).toBeTruthy();
  fireEvent.change(screen.getByPlaceholderText('مساحة (هـ)'), { target: { value: '0' } });
  expect(ask.hasAttribute('disabled')).toBe(true);
  expect(screen.queryByText('تصنيف تقريبي')).toBeNull();
});
