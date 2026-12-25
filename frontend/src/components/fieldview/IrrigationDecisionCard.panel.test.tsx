import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import IrrigationDecisionCard from './IrrigationDecisionCard';

vi.mock('./FieldWaterBalance', () => { throw new Error('the chunk is gone'); });
vi.mock('../../hooks/useFieldIrrigationRecommendation', async importOriginal => ({
  ...await importOriginal<typeof import('../../hooks/useFieldIrrigationRecommendation')>(),
  useFieldIrrigationRecommendation: () => ({ loading: true }),
}));

it('keeps the page when the balance panel cannot be loaded', async () => {
  render(<QueryClientProvider client={new QueryClient()}><IrrigationDecisionCard fieldId="f" /></QueryClientProvider>);
  expect(await screen.findByText(/تعذّر تحميل رصيد الماء/)).toBeTruthy();
  expect(screen.getByTestId('irrigation-decision-recommendation')).toBeTruthy();
});
