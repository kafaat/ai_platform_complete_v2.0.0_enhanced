import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import fixture from './economicComparison.fixture.json';
import { economicInputs, inputKeys } from '../../services/api/scenarioEconomics';
import WhatIfScenariosCard from './WhatIfScenariosCard';

const post = vi.hoisted(() => vi.fn());
vi.mock('../../services/api/client', () => ({ kongApi: { post } }));
vi.mock('../../hooks/useApi', () => ({
  useScenarioTemperature: () => ({}), useScenarioPlantingDate: () => ({}),
  useScenarioRainfall: () => ({}), useScenarioWaterTwin: () => ({}),
}));
vi.mock('../ds', () => ({ T: {} }));
afterEach(() => { cleanup(); post.mockReset(); });
const change = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const compare = () => fireEvent.click(screen.getByText('قارن اقتصادياً'));

function mount() {
  render(<WhatIfScenariosCard fieldId="a" />);
  fireEvent.click(screen.getByText('الاقتصاد'));
  change('رمز العملة', 'yer');
}

it('sends the FastAPI fixture in canonical units and excludes the incomplete alternative', async () => {
  post.mockResolvedValue({ data: fixture.response });
  mount();
  change('وحدة الإنتاج', 'kg');
  fireEvent.click(screen.getByText('إضافة بديل'));
  [fixture.request.baseline, ...fixture.request.alternatives].forEach((row, index) => {
    for (const key of inputKeys) {
      const label = (index ? 'البديل ' + index : 'الأساس') + ' ' + economicInputs[key];
      const value = row[key];
      if (value == null) continue;
      change(label, key === 'expected_yield_t_ha' ? '٢٠٠٠' : key === 'crop_price_per_t' ? '۱٫۵'
        : value === 0 ? '٠' : String(value));
    }
  });
  compare();
  await screen.findByText(/فرق الهامش عن الأساس 360/);
  expect(post).toHaveBeenCalledTimes(1);
  expect(post.mock.calls[0].slice(0, 2)).toEqual(['/api/v1/scenario/economics', fixture.request]);
  expect(screen.getByText(/لم يُقيّم.*سعر كيلوغرام السماد/)).toBeTruthy();
  expect(screen.getByText(/البديل 2.*الأعلى/)).toBeTruthy();
  expect(screen.getByText(/مجموع التكاليف 0.*العائد غير معرّف/)).toBeTruthy();
  change('وحدة الإنتاج', 't');
  expect(screen.queryByText(/فرق الهامش/)).toBeNull();
  expect((screen.getByLabelText('الأساس الإنتاج المتوقع') as HTMLInputElement).value).toBe('');
  expect((screen.getByLabelText('الأساس ماء الري (م³/هـ)') as HTMLInputElement).value).toBe('100');
});

it('refuses negative or invalid numbers before sending and refuses a mismatched response', async () => {
  mount();
  for (const v of ['-۱', '12abc']) {
    change('الأساس سعر المحصول', v);
    compare();
    expect(screen.getByRole('alert').textContent).toContain('سعر المحصول');
  }
  expect(post).not.toHaveBeenCalled();
  post.mockResolvedValue({ data: fixture.response });
  change('الأساس سعر المحصول', '٠');
  compare();
  await screen.findByText(/تعذّر إتمام المقارنة/);
  expect(post.mock.calls[0][1].baseline.expected_yield_t_ha).toBeNull();
  expect(screen.queryByText(/الأعلى/)).toBeNull();
});
