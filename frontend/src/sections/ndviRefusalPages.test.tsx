import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import CropStatePage from './CropStatePage';
import ScenarioComparePage from './ScenarioComparePage';
import { computeProfitAwareDecision } from '../services/api';

const refusal = vi.hoisted(() => ({ now: undefined as unknown }));
vi.mock('../services/api', async original => ({
  ...(await original<typeof import('../services/api')>()),
  computeProfitAwareDecision: vi.fn(),
}));
vi.mock('../hooks/useApi', async original => ({
  ...(await original<typeof import('../hooks/useApi')>()),
  useFields: () => ({ data: undefined }),
  useCropDecision: () => ({ isError: true, error: refusal.now, mutate: vi.fn() }),
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({ options: [], isLoading: false, fieldId: null, setFieldId: vi.fn() }),
}));
afterEach(cleanup);

const refused = (key: string) => ({ response: { status: 422, data: { detail: [{ loc: ['body', key] }] } } });
const told = /اكتبها كسرًا، مثل 0\.75/;

it.each([['ndvi', 1], ['stage', 0]])('says on both pages why a typed NDVI was refused, and only then: %s', async (key, times) => {
  refusal.now = refused(key);
  render(<MemoryRouter><CropStatePage /></MemoryRouter>);
  expect(screen.getByText('تعذّر تقييم حالة المحصول')).toBeTruthy();
  expect(screen.queryAllByText(told)).toHaveLength(times);
  cleanup();

  vi.mocked(computeProfitAwareDecision).mockRejectedValue(refused(key));
  render(<MemoryRouter><ScenarioComparePage /></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: /قارن/ }));
  await screen.findByText('تعذّرت المقارنة');
  expect(screen.queryAllByText(told)).toHaveLength(times);
});
