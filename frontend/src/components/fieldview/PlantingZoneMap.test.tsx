import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import CropPropagationCard from './CropPropagationCard';
import PlantingZoneMap, { type PlantingZone } from './PlantingZoneMap';

afterEach(cleanup);

const west: PlantingZone = {
  zone_id: 'غرب', polygon: [[0, 0], [3, 0], [3, 3], [0, 3], [0, 0]],
  status: 'UNKNOWN', reason_ar: 'تحليل التربة غائب',
};
const east: PlantingZone = {
  zone_id: 'شرق', polygon: [[3, 0], [3, 3], [5, 3], [5, 0]],
  status: 'CONFLICT', reason_ar: 'تعارض قياسات الملوحة',
};

it('keeps adjacent rings distinct and displays only the selected evidence', () => {
  const { container, rerender } = render(<PlantingZoneMap zones={[west, east]} />);
  const outlines = container.querySelectorAll('polygon');
  expect(outlines.length).toBe(2);
  expect(screen.getByRole('status').textContent).toContain(west.reason_ar);
  fireEvent.click(outlines[1]);
  expect(screen.getByRole('status').textContent).toContain(east.reason_ar);
  expect(screen.getByRole('status').textContent).not.toContain(west.reason_ar);
  fireEvent.click(screen.getByRole('button', { name: /غرب/ }));
  expect(screen.getByRole('status').textContent).toContain(west.reason_ar);
  rerender(<PlantingZoneMap zones={[east]} />);
  expect(screen.getByRole('status').textContent).toContain(east.reason_ar);
});

it.each([
  ['missing', []],
  ['duplicate ID', [west, { ...east, zone_id: west.zone_id }]],
  ['same polygon', [west, { ...east, polygon: west.polygon }]],
  ['nested', [west, { ...east, polygon: [[1, 1], [1, 2], [2, 1]] }]],
  ['crossing', [west, { ...east, polygon: [[2, -1], [3, 1], [4, -1]] }]],
  ['collinear', [{ ...east, polygon: [[0, 1], [1, 1], [2, 1]] }]],
  ['self-intersection', [{ ...east, polygon: [[0, 0], [1, 2], [0, 2], [2, 0]] }]],
  ['non-finite', [{ ...east, polygon: [[0, 0], [1, 1], [0, NaN]] }]],
] as const)('omits the map for %s geometry', (_, zones) => {
  const { container } = render(<PlantingZoneMap zones={zones} />);
  expect(container.querySelector('svg')).toBeNull();
  expect(screen.getByRole('status').textContent).toContain('الحدود');
});

it('does not fill missing space or create an overall field rating', () => {
  const separate = { ...east, polygon: [[9, 0], [10, 0], [9, 1]] };
  const { container } = render(<PlantingZoneMap zones={[west, separate]} />);
  expect(container.querySelectorAll('polygon').length).toBe(2);
  expect(screen.getByText(/خارج المناطق/)).toBeTruthy();
  expect(screen.queryByText(/%|٪|درجة الحقل/)).toBeNull();
});

const post = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', () => ({ kongApi: { get: vi.fn(), post } }));
vi.mock('../ds', () => ({ T: { line: '#fff', muted: '#ccc', ink: '#fff', faint: '#aaa' } }));

function payload() {
  return {
    ph: 7, ec_dsm: 1, irrigated: false,
    scenario: {
      area_ha: 1, start_date: '2026-11-01', initial_store_mm: 0, storage_mm: 30,
      source_ref: 'synthetic', root_zone_confirmed: true, leaching_fraction: 0, goal: 'water',
      cases: [{ crop: 'wheat' }, { crop: 'barley' }],
      days: [{ et0_mm: 5, effective_rain_mm: 0 }],
      zones: [west, east].map(({ zone_id, polygon }) => ({ zone_id, polygon })),
    },
  };
}

it('posts only the full scenario, switches crops and clears stale comparisons', async () => {
  const request = payload();
  const response = {
    display_only: true, decision: 'HOLD', goal: 'water', comparison_order: [],
    comparison: [
      { crop: 'wheat', name_ar: 'قمح', status: 'UNKNOWN', missing: ['variety'], zones: [west] },
      { crop: 'barley', name_ar: 'شعير', status: 'CONFLICT', conflicts: ['zone:شرق'], zones: [east] },
    ],
  };
  post.mockResolvedValueOnce({ data: response }).mockResolvedValueOnce({
    data: { ...response, comparison: [{ ...response.comparison[0], zones: [] }] },
  });
  render(<QueryClientProvider client={new QueryClient()}><CropPropagationCard /></QueryClientProvider>);
  fireEvent.click(await screen.findByText('مقارنة سيناريوهات الزراعة'));
  fireEvent.click(screen.getByRole('button', { name: /JSON/ }));
  const input = screen.getByLabelText('طلب المقارنة بصيغة JSON');
  const compare = screen.getByRole('button', { name: 'قارن الحالات' });
  fireEvent.change(input, { target: { value: JSON.stringify({ ...request, crops: ['wheat'] }) } });
  fireEvent.click(compare);
  expect(post).not.toHaveBeenCalled();
  fireEvent.change(input, { target: { value: JSON.stringify(request) } });
  fireEvent.click(compare);
  expect(await screen.findByText(/تحليل التربة غائب/)).toBeTruthy();
  expect(post).toHaveBeenCalledWith('/api/v1/crop-suitability', request, expect.objectContaining({ signal: expect.anything() }));
  fireEvent.click(screen.getByRole('button', { name: /شعير/ }));
  expect(screen.getByText(/تعارض قياسات الملوحة/)).toBeTruthy();
  fireEvent.change(input, { target: { value: '{' } });
  expect(screen.queryByText(/تعارض قياسات الملوحة/)).toBeNull();
  request.scenario.zones = [];
  request.scenario.cases.pop();
  fireEvent.change(input, { target: { value: JSON.stringify(request) } });
  fireEvent.click(compare);
  expect(await screen.findByText(/الصنف/)).toBeTruthy();
  expect(screen.queryByLabelText('ملاءمة المحصول حسب المنطقة')).toBeNull();
  expect(post).toHaveBeenCalledTimes(2);
});


it('keeps exclusions visible alongside the water budget and distinct soil thresholds', async () => {
  const request = payload();
  request.scenario.zones = [];
  request.scenario.cases.pop();
  post.mockResolvedValueOnce({ data: {
    display_only: true, decision: 'HOLD', goal: 'water', comparison_order: [],
    comparison: [{
      crop: 'wheat', status: 'EXCLUDED', limits: ['germination'],
      germination_max_ds_m: 4.5, yield_onset_ds_m: 6, governing_max_ds_m: 10,
      water: { gross_m3: 6083.8, peak_m3: 67.6, peak_deficit_m3: 0,
        seasonal_deficit_m3: 0, feasible_ha: 1, monthly_m3: { '2026-11': 769.4 } },
    }],
  } });
  render(<QueryClientProvider client={new QueryClient()}><CropPropagationCard /></QueryClientProvider>);
  fireEvent.click(await screen.findByText('مقارنة سيناريوهات الزراعة'));
  fireEvent.click(screen.getByRole('button', { name: /JSON/ }));
  fireEvent.change(screen.getByLabelText('طلب المقارنة بصيغة JSON'), {
    target: { value: JSON.stringify(request) },
  });
  fireEvent.click(screen.getByRole('button', { name: 'قارن الحالات' }));
  expect(await screen.findByText(/موانع · حد الإنبات/)).toBeTruthy();
  expect(screen.getByText(/حد الإنبات 4.50/)).toBeTruthy();
  expect(screen.getByText(/بداية تراجع الغلة 6.00/)).toBeTruthy();
  expect(screen.getByText(/حد الجذور 10.00/)).toBeTruthy();
  expect(screen.getByText(/769.4 م³/)).toBeTruthy();
  expect(screen.queryByText(/ترتيب الحالات/)).toBeNull();
});
