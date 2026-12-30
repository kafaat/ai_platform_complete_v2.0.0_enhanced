import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import CropPropagationCard from './CropPropagationCard';
import { kongApi } from '../../services/api';

vi.mock('./PlantingScenarioPanel', () => ({ default: () => null }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it('says that a seed source was not assessed, and asks again on the next press', async () => {
  const post = vi.spyOn(kongApi, 'post')
    .mockRejectedValueOnce({ response: { status: 422, data: {} } })
    .mockResolvedValueOnce({
      data: { acceptable: true, summary_ar: 'مصدر مقبول', flags_ar: [], disclaimer_ar: 'إرشادي' },
    });
  render(
    <QueryClientProvider client={new QueryClient()}><CropPropagationCard /></QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole('button', { name: /تقييم مصدر البذار/ }));
  fireEvent.change(screen.getByLabelText(/النقاوة/), { target: { value: '140' } });
  const assess = screen.getByRole('button', { name: 'قيّم المصدر' });
  fireEvent.click(assess);
  expect((await screen.findByRole('alert')).textContent).toMatch(/تعذّر تقييم المصدر/);
  fireEvent.click(assess);
  expect(await screen.findByText(/مصدر مقبول/)).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(post).toHaveBeenCalledTimes(2);
});
