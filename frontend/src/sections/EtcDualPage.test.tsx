import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import EtcDualPage from './EtcDualPage';
import { computeFieldEtcDual } from '../services/api';

vi.mock('../services/api', async original => ({
  ...(await original<typeof import('../services/api')>()),
  computeFieldEtcDual: vi.fn(),
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({ options: [{ id: 'f1', name: 'f1' }], isLoading: false, fieldId: 'f1', setFieldId: vi.fn() }),
}));

const answer = (review?: boolean) => ({
  et0_mm: 6, kcb: 1, ks: 1, kc_max: 1.2, kr: 1, few: 0.5, ke: 0.1, kc_dual: 1.1, etc_dual_mm: 6.6, etc_single_mm: 6,
  stage: 'mid', assumptions: [], field_id: 'f1', ndvi: { used: null, source: 'none', date: null },
  inputs: {
    crop_id: 'wheat', days_after_planting: 60, soil_ece: 0,
    soil_ece_source: 'default_ece_unknown_last_ece_too_old', salinity_review_required: review,
  },
});

beforeEach(() => { vi.mocked(computeFieldEtcDual).mockReset(); });
afterEach(cleanup);

it.each([[true, 1], [false, 0], [undefined, 0]])(
  'asks for a review of a critical salinity that is past its age (%s)', async (review, told) => {
    vi.mocked(computeFieldEtcDual).mockResolvedValue(answer(review));
    render(<MemoryRouter><EtcDualPage /></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: 'احسب' }));
    await screen.findByText('default_ece_unknown_last_ece_too_old');
    expect(screen.queryAllByText(/تلزم مراجعة بشريّة/)).toHaveLength(told);
  });

it('takes the earlier answer off the screen when a box holds no number', async () => {
  vi.mocked(computeFieldEtcDual).mockResolvedValue(answer());
  render(<MemoryRouter><EtcDualPage /></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: 'احسب' }));
  await screen.findByText('default_ece_unknown_last_ece_too_old');
  fireEvent.change(screen.getByLabelText(/رياح/), { target: { value: '12x' } });
  fireEvent.click(screen.getByRole('button', { name: 'احسب' }));
  expect(screen.getByRole('alert').textContent).toContain('«12x»');
  expect(screen.queryByText('default_ece_unknown_last_ece_too_old')).toBeNull();
});

it.each([[['body', 'ndvi'], 'قيمة NDVI تكون بين 1- و1. اكتبها كسرًا، مثل 0.75.'], [['body', 'fw'], 'تعذّر حساب ETc المزدوج.']])(
  'says why the server refused %s', async (loc, told) => {
    vi.mocked(computeFieldEtcDual).mockRejectedValue({ response: { status: 422, data: { detail: [{ loc }] } } });
    render(<MemoryRouter><EtcDualPage /></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: 'احسب' }));
    expect(await screen.findByText(told)).toBeTruthy();
  });
