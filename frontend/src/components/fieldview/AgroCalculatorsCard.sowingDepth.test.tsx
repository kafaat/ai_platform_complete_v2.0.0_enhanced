import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', async (original) => {
  const real = await original<typeof import('../../services/api')>();
  return { ...real, kongApi: { ...real.kongApi, get } };
});

import AgroCalculatorsCard from './AgroCalculatorsCard';

const reference = {
  supported: true, status: 'reference_only', operational_eligible: false, recommended_depth_mm: null,
  reference_range_mm: { min: 20, max: 40 }, candidate_range_mm: null,
  source: 'a published table', source_scope: 'نطاق عامّ', message_ar: 'نطاق مرجعي فقط',
};

const asked = () => get.mock.calls.filter(([url]) => url === '/api/v1/seed/sowing-depth').map(([, o]) => o.params);

beforeEach(() => {
  get.mockReset();
  get.mockImplementation(async (_url: string, options?: { params?: Record<string, unknown> }) => ({
    data: options?.params?.seedbed_risk === 'clear'
      ? { ...reference, status: 'advisory_candidate', candidate_range_mm: { min: 25, max: 40 } }
      : reference,
  }));
  render(
    <QueryClientProvider client={new QueryClient()}><AgroCalculatorsCard /></QueryClientProvider>,
  );
});

it('asks nothing before a crop is chosen, then shows the reference range with its source', async () => {
  expect(asked()).toEqual([]);
  fireEvent.change(screen.getByLabelText('المحصول', { selector: '#agro-depth-crop' }), { target: { value: 'wheat' } });
  expect(await screen.findByText(/النطاق المرجعي: 20–40 مم/)).toBeTruthy();
  expect(screen.getByText(/a published table/)).toBeTruthy();
  expect(screen.getByText(/لا يُستخدم للتحكم بالآلة/)).toBeTruthy();
  expect(screen.queryByText(/تقاطع استرشادي/)).toBeNull();
});

it('withdraws the overlap when the moist layer it was judged on changes', async () => {
  fireEvent.change(screen.getByLabelText('المحصول', { selector: '#agro-depth-crop' }), { target: { value: 'wheat' } });
  fireEvent.change(screen.getByLabelText(/بداية الرطوبة/), { target: { value: '25' } });
  fireEvent.change(screen.getByLabelText(/نهاية الرطوبة/), { target: { value: '60' } });
  fireEvent.change(screen.getByLabelText(/تقييم يدوي/), { target: { value: 'clear' } });
  expect(await screen.findByText(/تقاطع استرشادي: 25–40 مم/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/نهاية الرطوبة/), { target: { value: '30' } });
  await waitFor(() => expect(screen.queryByText(/تقاطع استرشادي/)).toBeNull());
  expect(asked().slice(-1)[0]).toMatchObject({ moisture_from_mm: 25, moisture_to_mm: 30, seedbed_risk: 'unknown' });
});
