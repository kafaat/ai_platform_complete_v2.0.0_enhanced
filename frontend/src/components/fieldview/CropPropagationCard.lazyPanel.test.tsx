import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import CropPropagationCard from './CropPropagationCard';

vi.mock('./PlantingScenarioPanel', () => {
  throw new Error('chunk not reachable');
});
afterEach(cleanup);

it('says that the planting comparison did not load and keeps the rest of the card', async () => {
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}><CropPropagationCard /></QueryClientProvider>,
  );
  expect(screen.getByText(/جارٍ تحميل مقارنة الزراعة/)).toBeTruthy();
  const buttons = container.querySelectorAll('button').length;
  expect(buttons).toBeGreaterThan(0);
  expect(await screen.findByText(/تعذّر تحميل مقارنة الزراعة/)).toBeTruthy();
  expect(container.querySelectorAll('button').length).toBe(buttons);
});
