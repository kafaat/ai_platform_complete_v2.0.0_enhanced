import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', async (original) => ({
  ...(await original<Record<string, unknown>>()),
  kongApi: { get, post: vi.fn() },
}));

import DecisionDeepPanel from './DecisionDeepPanel';

afterEach(() => { cleanup(); get.mockReset(); });

it('asks how the EC was measured and shows that a low one rules nothing out', async () => {
  get.mockImplementation(async (url: string) => ({
    data: url.endsWith('/for-location')
      ? { supported: true, salinity_note_ar: 'فالقيمة لا تنفي الملوحة' }
      : {},
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DecisionDeepPanel />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByPlaceholderText('محافظة/مديريّة'), { target: { value: 'مأرب' } });
  expect(screen.queryByLabelText('طريقة قياس EC التربة')).toBeNull();
  fireEvent.change(screen.getByPlaceholderText('EC (dS/m)'), { target: { value: '1.2' } });
  fireEvent.change(screen.getByLabelText('طريقة قياس EC التربة'), { target: { value: 'soil_water_1_5' } });
  fireEvent.click(screen.getByRole('button', { name: 'اطلب القرار' }));

  await waitFor(() => expect(screen.getByText('فالقيمة لا تنفي الملوحة')).toBeTruthy());
  expect(get.mock.calls.filter(([url]) => String(url).endsWith('/for-location'))).toEqual([
    ['/api/v1/decision/for-location', {
      params: { location: 'مأرب', soil_ec_dsm: 1.2, soil_ec_method: 'soil_water_1_5' },
    }],
  ]);
});
