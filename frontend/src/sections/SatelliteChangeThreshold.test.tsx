// خريطة التغيّر تقول متى كان حدّها من إعداد المزرعة، وتصمت حين لا مقارنة معروضة.
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

const change = vi.hoisted(() => ({ state: {} as Record<string, unknown> }));
const series = vi.hoisted(() => ({
  raster: {} as Record<string, unknown>,
  vegetation: {} as Record<string, unknown>,
}));
const idle = { data: undefined, isLoading: false, isError: false, error: null, refetch: vi.fn() };

vi.mock('../hooks/useApi', async (original) => {
  const actual = await original<Record<string, unknown>>();
  const queries = Object.fromEntries(
    Object.entries(actual).map(([name, value]) => [name, name.startsWith('use') ? () => idle : value]),
  );
  return {
    ...queries,
    useAnalyzeVegetation: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useFieldTimeseries: () => ({
      ...idle,
      data: { available: true, points: ['2026-12-01', '2026-12-11'].map((day) => ({
        datetime: `${day}T08:00:00Z`, mean: 0.4, quality_status: 'validated', approved: true,
      })) },
      ...series.raster,
    }),
    useVegetationTimeseries: () => ({ ...idle, ...series.vegetation }),
    useFieldChange: () => ({ ...idle, ...change.state }),
  };
});
vi.mock('../hooks/useScouting', () => ({
  useScoutingPins: () => idle,
  useCreateScoutingPin: () => ({ mutate: vi.fn(), isPending: false }),
  useCropScoutingIssues: () => idle,
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({
    options: [{ id: 'f-1', name: 'حقل' }], isLoading: false, isError: false, refetch: vi.fn(),
    fieldId: 'f-1', field: { id: 'f-1', name: 'حقل' }, setFieldId: vi.fn(),
  }),
}));
vi.mock('../lib/imageApproval', async (original) => ({
  ...(await original<Record<string, unknown>>()),
  isApproved: () => true,
}));
vi.mock('../components/FieldIndicatorMap', () => ({ default: () => null }));

import SatellitePage from './SatellitePage';

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });

const NOTE = /من إعداد المزرعة/;
const measured = {
  available: true, improved_pct: 10, degraded_pct: 5, stable_pct: 85, mean_delta: 0.01,
  thresholds: { slight: 0.08, strong: 0.15, slight_from: 'farm_setting' },
};
const shown = (state: Record<string, unknown>) => {
  change.state = state;
  render(<MemoryRouter><SatellitePage /></MemoryRouter>);
};

describe('حدّ خريطة التغيّر', () => {
  beforeEach(() => { change.state = {}; });

  it('يُذكر حين جاء من إعداد المزرعة', () => {
    shown({ data: measured });
    expect(screen.getByText(NOTE)).toBeTruthy();
  });

  it('وتعذّر قراءته يُعلن: الحدّ المستعمل هو الافتراضي', () => {
    shown({ data: { ...measured, thresholds: { ...measured.thresholds, slight_from: 'service_default_farm_value_unread' } } });
    expect(screen.getByText(/تعذّرت قراءة إعداد المزرعة .*الحدّ الافتراضي \(0\.08\)/)).toBeTruthy();
  });

  it.each([
    ['الافتراضي', { data: { ...measured, thresholds: { ...measured.thresholds, slight_from: 'service_default' } } }],
    ['نتيجة غير متاحة', { data: { ...measured, available: false } }],
    ['خطأ مع نتيجة سابقة', { data: measured, isError: true }],
    ['تحميل', { data: measured, isLoading: true }],
  ])('لا يُذكر: %s', (_name, state) => {
    shown(state);
    expect(screen.getByText('كشف التغيّر')).toBeTruthy();
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});


describe('تنبيهات تعذّر قراءة الصور بعد فشل التحديث', () => {
  beforeEach(() => { series.raster = {}; series.vegetation = {}; });
  it.each(['raster', 'vegetation'])('لا تحجب قياسات %s القديمة فجوة المصدر الآخر', (failed) => {
    const day = '2026-12-01';
    const fresh = { data: { available: true, points: [], unreadable_dates: [day] } };
    if (failed === 'raster') {
      series.raster = { isError: true };
      series.vegetation = fresh;
    } else {
      series.raster = fresh;
      series.vegetation = { isError: true, data: { timeseries: [{ date: day, ndvi: 0.4 }] } };
    }
    shown({});
    expect(screen.getByTestId('unreadable-images').textContent).toContain(day);
  });
});
