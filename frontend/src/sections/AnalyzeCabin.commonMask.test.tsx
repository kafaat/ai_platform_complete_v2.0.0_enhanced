// AnalyzeCabin asks for the common-mask trend and shows its field coverage and line-fit
// quality. A trend over too small a common area is declared, not drawn as a direction.
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';

const st = vi.hoisted(() => ({
  ts: undefined as unknown,
  veg: undefined as unknown,
  rasterError: false,
  vegError: false,
  calls: [] as unknown[][],
}));
const idle = { data: undefined, isLoading: false, isError: false };
vi.mock('../hooks/useApi', () => ({
  useFieldTimeseries: (...args: unknown[]) => {
    st.calls.push(args);
    return { data: st.ts, isLoading: false, isError: st.rasterError };
  },
  useVegetationTimeseries: () => ({ data: st.veg, isLoading: false, isError: st.vegError }),
  useDiseaseRisk: () => idle,
  useSeasons: () => idle,
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({
    options: [{ id: 'f1', name: 'حقل ١' }], fieldId: 'f1', setFieldId: vi.fn(), isLoading: false, isError: false,
  }),
}));

// The chart's plotted series is read from the data handed to LineChart (jsdom has no layout).
vi.mock('recharts', () => {
  const Pass = ({ children }: { children?: React.ReactNode }) => <div>{children}</div>;
  const Nil = () => null;
  return {
    ResponsiveContainer: Pass,
    LineChart: ({ data }: { data: unknown }) => <div data-testid="chart" data-series={JSON.stringify(data)} />,
    Line: Nil, XAxis: Nil, YAxis: Nil, CartesianGrid: Nil, Tooltip: Nil,
  };
});

import AnalyzeCabin from './AnalyzeCabin';

// F01 witness: a constant field whose valid area shifts reads 0.43 then 0.57 per scene,
// and 0.5 / 0.5 on the common mask.
const points = [
  { datetime: '2026-01-10', mean: 0.43, common_mask_mean: 0.5 },
  { datetime: '2026-03-10', mean: 0.57, common_mask_mean: 0.5 },
];
const plotted = () =>
  (JSON.parse(screen.getByTestId('chart').getAttribute('data-series') ?? '[]') as { value: number }[])
    .map((p) => p.value);

beforeAll(() => {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
});

afterEach(() => { cleanup(); st.calls = []; st.ts = st.veg = undefined; st.rasterError = st.vegError = false; });

describe('AnalyzeCabin common-mask trend', () => {
  it('requests the common mask and shows coverage and fit quality', () => {
    st.ts = {
      available: true, points,
      trend: { slope: 0, direction: 'stable', points: 2, fit_quality: 'undetermined' },
      common_mask: { status: 'ok', common_coverage_ratio: 0.5, scenes_used: 2, scenes_excluded: 1 },
    };
    render(<AnalyzeCabin />);
    expect(st.calls[0]).toEqual(['f1', 'ndvi', '', { commonMask: true }]);
    const q = screen.getByTestId('trend-quality').textContent ?? '';
    expect(q).toContain('50%');
    expect(q).toContain('2 مشهد');
    expect(q).toContain('استُبعد 1');
    expect(q).toContain('غير محدّدة');
    expect(screen.getByText(/مستقرّ/)).toBeInTheDocument();
  });

  it('plots the common-mask means when the mask is ok (no fake trend)', () => {
    st.ts = {
      available: true, points,
      trend: { slope: 0, direction: 'stable', points: 2 },
      common_mask: { status: 'ok', common_coverage_ratio: 0.6, scenes_used: 2 },
    };
    render(<AnalyzeCabin />);
    expect(plotted()).toEqual([0.5, 0.5]);
    expect(screen.getByTestId('series-basis').textContent).toContain('القناع المشترك');
    expect(screen.queryByTestId('series-not-comparable')).not.toBeInTheDocument();
  });

  it('drops a scene the mask excluded instead of plotting its per-scene mean', () => {
    st.ts = {
      available: true,
      points: [...points, { datetime: '2026-04-10', mean: 0.2, common_mask_mean: null }],
      trend: { slope: 0, direction: 'stable', points: 2 },
      common_mask: { status: 'ok', common_coverage_ratio: 0.6, scenes_used: 2, scenes_excluded: 1 },
    };
    render(<AnalyzeCabin />);
    expect(plotted()).toEqual([0.5, 0.5]);
  });

  it.each([
    ['insufficient coverage', { status: 'insufficient_common_coverage', common_coverage_ratio: 0.1, scenes_used: 2 }],
    ['unavailable mask', { status: 'unavailable', reason: 'no_grid' }],
    ['no mask reported', undefined],
  ])('%s: plots per-scene means labelled not comparable, with no trend', (_name, mask) => {
    st.ts = {
      available: true, points,
      trend: { slope: 0.07, direction: 'improving', points: 2, fit_quality: 'linear' },
      ...(mask ? { common_mask: mask } : {}),
    };
    render(<AnalyzeCabin />);
    expect(plotted()).toEqual([0.43, 0.57]);
    expect(screen.getByTestId('series-not-comparable').textContent).toContain('غير قابلة للمقارنة');
    expect(screen.queryByTestId('series-basis')).not.toBeInTheDocument();
    expect(screen.queryByText(/صاعد/)).not.toBeInTheDocument();
    expect(screen.queryByText(/خطّيّة/)).not.toBeInTheDocument();
  });

  it('leaves a drone image out of the line and of the latest value', () => {
    st.ts = {
      available: true,
      points: [...points, { datetime: '2026-04-10', mean: 0.8, quality_gate_passed: true, drone_image: true }],
      common_mask: { status: 'unavailable', reason: 'no_grid' },
    };
    render(<AnalyzeCabin />);
    expect(plotted()).toEqual([0.43, 0.57]);
    expect(screen.queryByText(/80/)).not.toBeInTheDocument();
  });

  it('leaves an image that was not approved out of the per-scene means', () => {
    st.ts = {
      available: true,
      points: [...points, { datetime: '2026-04-10', mean: 0.21, quality_gate_passed: false }],
      common_mask: { status: 'unavailable', reason: 'no_grid' },
    };
    render(<AnalyzeCabin />);
    expect(plotted()).toEqual([0.43, 0.57]);
  });

  it('declares insufficient common coverage instead of a direction', () => {
    st.ts = {
      available: true, points,
      trend: { slope: null, direction: 'insufficient_common_coverage', points: 2 },
      common_mask: { status: 'insufficient_common_coverage', common_coverage_ratio: 0.1, scenes_used: 2 },
    };
    render(<AnalyzeCabin />);
    expect(screen.getByTestId('trend-insufficient')).toBeInTheDocument();
    expect(screen.queryByText(/مستقرّ/)).not.toBeInTheDocument();
    expect(screen.getByTestId('trend-quality').textContent).toContain('10%');
  });

  it('reads the backend direction names (improving)', () => {
    st.ts = {
      available: true, points,
      trend: { slope: 0.07, direction: 'improving', points: 2, fit_quality: 'linear' },
      common_mask: { status: 'ok', common_coverage_ratio: 0.9, scenes_used: 2 },
    };
    render(<AnalyzeCabin />);
    expect(screen.getByText(/صاعد/)).toBeInTheDocument();
    expect(screen.getByTestId('trend-quality').textContent).toContain('خطّيّة');
  });
});

describe('AnalyzeCabin unreadable scenes', () => {
  it('reports unreadable days from both successful sources and excludes days with plotted values', () => {
    st.ts = { available: true, points, unreadable_dates: ['2026-02-10'] };
    st.veg = { timeseries: [{ date: '2026-01-10', ndvi: 0.43 }], unreadable_dates: ['2026-01-10', '2026-02-11'] };
    render(<AnalyzeCabin />);
    expect(screen.getByTestId('unreadable-images').textContent).toContain('2026-02-10');
    expect(screen.getByTestId('unreadable-images').textContent).toContain('2026-02-11');
    expect(screen.getByTestId('unreadable-images').textContent).not.toContain('2026-01-10');
    expect(plotted()).toEqual([0.43, 0.57]);
  });

  it('keeps the vegetation fallback and both named gaps when raster returns no points', () => {
    st.ts = { available: false, points: [], unreadable_dates: ['2026-02-10'] };
    st.veg = { timeseries: [{ date: '2026-01-10', ndvi: 0.43 }], unreadable_dates: ['2026-02-11'] };
    render(<AnalyzeCabin />);
    expect(screen.getByTestId('unreadable-images').textContent).toContain('2026-02-11');
    expect(screen.getByTestId('unreadable-images').textContent).toContain('2026-02-10');
    expect(plotted()).toEqual([0.43]);
  });

  it('names a gap even if no points could be plotted, and clears the note on a failing request', () => {
    st.ts = { available: false, points: [], unreadable_dates: ['2026-02-10'] };
    const { rerender } = render(<AnalyzeCabin />);
    expect(screen.getByTestId('unreadable-images').textContent).toContain('2026-02-10');
    st.rasterError = true;
    rerender(<AnalyzeCabin />);
    expect(screen.queryByTestId('unreadable-images')).not.toBeInTheDocument();
  });

  it('keeps the raster gap when a vegetation refresh fails with cached gaps', () => {
    st.ts = { available: true, points, unreadable_dates: ['2026-02-10'] };
    st.veg = { timeseries: [], unreadable_dates: ['2026-02-11'] };
    const { rerender } = render(<AnalyzeCabin />);
    expect(screen.getByTestId('unreadable-images')).toHaveTextContent('2026-02-11');

    st.vegError = true;
    rerender(<AnalyzeCabin />);
    const note = screen.getByTestId('unreadable-images');
    expect(note).toHaveTextContent('2026-02-10');
    expect(note).not.toHaveTextContent('2026-02-11');
    expect(plotted()).toEqual([0.43, 0.57]);
  });
});
