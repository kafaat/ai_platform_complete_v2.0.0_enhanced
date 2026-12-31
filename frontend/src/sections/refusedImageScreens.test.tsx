// An image raster-service refuses to approve stays on the screens for display, and no screen draws
// a conclusion from it: no line, no comparison, no classification, no zones, no "the field is uniform".
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

const st = vi.hoisted(() => ({ ts: undefined as unknown, timeline: undefined as unknown, grid: undefined as unknown, compared: [] as string[][] }));
const idle = { data: undefined, isLoading: false, isError: false, refetch: () => {} };
const mutation = { mutate: () => {}, mutateAsync: async () => ({}), isPending: false };

vi.mock('../hooks/useApi', () => ({
  useFieldTimeseries: () => ({ ...idle, data: st.ts }),
  useIndicatorGrid: () => ({ ...idle, data: st.grid }),
  useFieldChange: (_f: string, _i: string, a: string, b: string) => { st.compared.push([a, b]); return idle; },
  useVegetationTimeseries: () => idle,
  useAnalyzeVegetation: () => mutation,
  useCurrentNDVI: () => idle,
  useFieldPrescription: () => idle,
  useFieldImageryTimeline: () => ({ ...idle, data: st.timeline }),
  useIndicatorsCatalog: () => idle,
  useSeasons: () => idle,
  useFieldRecommendations: () => idle,
}));
vi.mock('../hooks/useSelectedField', () => {
  const field = { id: 'f1', name: 'حقل ١', crop: 'قمح' };
  return {
    useSelectedField: () => ({
      ...idle, options: [field], fields: [field], field, fieldId: 'f1', setFieldId: () => {},
    }),
  };
});
vi.mock('../hooks/useScouting', () => ({
  useScoutingPins: () => idle, useCreateScoutingPin: () => mutation, useCropScoutingIssues: () => idle,
}));
vi.mock('../services/api', async (original) => ({
  ...(await original<typeof import('../services/api')>()),
  fetchFieldImageryAvailableDates: async () => [],
}));
vi.mock('../components/FieldIndicatorMap', () => ({ default: () => null }));
vi.mock('../components/FieldSelector', () => ({ default: () => null }));
vi.mock('../components/fieldhealth/LastRecordedNdvi', () => ({ default: () => null }));
vi.mock('../components/fieldhealth/ScoutingMap', () => ({ default: () => null }));
vi.mock('../components/insights/ScaleLegend', () => ({
  GradientScale: ({ value }: { value: number | null }) => <div data-testid="scale">{String(value)}</div>,
  SegmentedScale: ({ value }: { value: number | null }) => <div data-testid="scale">{String(value)}</div>,
}));
// The plotted series is read from the data handed to the chart (jsdom has no layout).
vi.mock('recharts', async (original) => {
  const Chart = ({ data }: { data: unknown }) => <div data-testid="chart" data-series={JSON.stringify(data)} />;
  return {
    ...(await original<typeof import('recharts')>()),
    ResponsiveContainer: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
    LineChart: Chart, AreaChart: Chart, BarChart: Chart,
  };
});

import AnalyticsPage from './AnalyticsPage';
import SatellitePage from './SatellitePage';
import SpatialIndicatorsPage from './SpatialIndicatorsPage';

const point = (day: string, mean: number, quality_gate_passed?: boolean) =>
  ({ datetime: `2026-0${day}T10:00:00Z`, mean, cloudy_pct: 3, quality_gate_passed });
const drone = (day: string, mean: number) => ({ ...point(day, mean, true), drone_image: true });
const series = (...points: unknown[]) =>
  ({ available: true, real_data: true, field_id: 'f1', index: 'ndvi', points });
const grid = (quality_gate_passed?: boolean) => ({
  real_data: true, grid: [[0.21, 0.21], [0.21, 0.21]], rows: 2, cols: 2, zones: [],
  stats: { mean: 0.21, min: 0.21, max: 0.21 }, bbox: [44, 15, 44.1, 15.1], indicator_product: { quality_gate_passed },
});
const drawn = () => screen.getAllByTestId('chart')
  .flatMap((c) => JSON.parse(c.getAttribute('data-series') ?? '[]') as { value?: number | null; ndvi?: number }[])
  .map((p) => (p.value === undefined ? p.ndvi : p.value));

beforeAll(() => {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
});
beforeEach(() => { st.ts = undefined; st.timeline = undefined; st.grid = undefined; st.compared = []; });
afterEach(cleanup);

const show = async (page: React.ReactElement) => {
  render(<MemoryRouter>{page}</MemoryRouter>);
  await waitFor(() => expect(document.body.textContent).not.toBe(''));
};

describe('SatellitePage', () => {
  it('says beside the saved grid when it is an older version of the image', async () => {
    st.ts = series(point('1-10', 0.4));
    const older = /شبكة المؤشّر المحفوظة.*تعذّرت قراءة النسخة الأحدث/;
    st.grid = { ...grid(false), successor_unreadable: true };
    await show(<SatellitePage />);
    expect(screen.getByText(older)).toBeInTheDocument();
    expect(screen.getByText(older)).toHaveStyle({ color: '#f0d68a' });
    cleanup();
    st.grid = grid(false);
    await show(<SatellitePage />);
    expect(screen.getByText(/شبكة المؤشّر المحفوظة/)).toBeInTheDocument();
    expect(screen.getByText(/شبكة المؤشّر المحفوظة/)).toHaveStyle({ color: '#9fe6b4' });
    expect(screen.queryByText(older)).not.toBeInTheDocument();
  });

  it('draws and compares approved dates only, and says how many are display-only', async () => {
    st.ts = series(point('1-05', 0.9, false), point('1-10', 0.4), point('2-10', 0.5, true), point('3-10', 0.1, false));
    await show(<SatellitePage />);
    expect(drawn()).toEqual([0.4, 0.5]);
    expect(screen.getByText(/2 للعرض فقط في الشريط/)).toBeInTheDocument();
    expect(st.compared.slice(-1)[0]).toEqual(['2026-01-10', '2026-02-10']);
    expect(screen.queryByRole('option', { name: '2026-03-10' })).not.toBeInTheDocument();
  });

  it('names an unreadable day that stands on the axis without a value, and no day with one', async () => {
    st.ts = {
      ...series(point('1-10', 0.4), point('3-10', 0.6)), unreadable_dates: ['2026-02-10', '2026-03-10'],
    };
    // The catalogue lists its images without opening them, so the unreadable day is among them.
    st.timeline = {
      items: ['2026-01-10', '2026-02-10', '2026-03-10'].map((date) => (
        { date, acquisition_datetime: `${date}T10:00:00Z`, cloud_pct: 3, thumbnail_url: null })),
    };
    await show(<SatellitePage />);
    expect(drawn()).toEqual([0.4, null, 0.6]);
    const note = screen.getByTestId('unreadable-images').textContent;
    expect(note).toContain('2026-02-10');
    expect(note).not.toContain('2026-03-10');
  });

  it('keeps the chosen dates while another series loads', async () => {
    const loaded = series(point('1-10', 0.4), point('2-10', 0.5), point('3-10', 0.6));
    st.ts = loaded;
    const page = () => <MemoryRouter><SatellitePage /></MemoryRouter>;
    const { rerender } = render(page());
    fireEvent.change(screen.getByLabelText(/من \(الأقدم\)/), { target: { value: '2026-02-10' } });
    expect(st.compared.slice(-1)[0]).toEqual(['2026-02-10', '2026-03-10']);
    st.ts = undefined;
    rerender(page());
    expect(st.compared.slice(-1)[0]).toEqual(['', '']);
    st.ts = loaded;
    rerender(page());
    expect(st.compared.slice(-1)[0]).toEqual(['2026-02-10', '2026-03-10']);
  });

  it('stops comparing a chosen date that is no longer on show', async () => {
    st.ts = series(point('1-10', 0.4), point('2-10', 0.5), point('3-10', 0.6));
    const page = () => <MemoryRouter><SatellitePage /></MemoryRouter>;
    const { rerender } = render(page());
    fireEvent.change(screen.getByLabelText(/من \(الأقدم\)/), { target: { value: '2026-02-10' } });
    expect(st.compared.slice(-1)[0]).toEqual(['2026-02-10', '2026-03-10']);
    st.ts = series(point('1-10', 0.4), point('2-10', 0.5, false), point('3-10', 0.6));
    rerender(page());
    expect(st.compared.slice(-1)[0]).toEqual(['2026-01-10', '2026-03-10']);
  });

  it('measures the change of a date from the approved date before it', async () => {
    st.ts = series(point('1-10', 0.4), point('2-10', 0.1, false), point('3-10', 0.45));
    await show(<SatellitePage />);
    expect(screen.getAllByText(/0\.05/)).toHaveLength(1);
    expect(screen.queryByText(/0\.3[05]/)).not.toBeInTheDocument();
  });

  it('compares nothing when one approved date is left', async () => {
    st.ts = series(point('1-10', 0.4), point('2-10', 0.5, false));
    await show(<SatellitePage />);
    expect(st.compared.slice(-1)[0]).toEqual(['', '']);
    expect(screen.getByText(/يلزم تاريخان معتمَدان/)).toBeInTheDocument();
  });

  it('shows a drone image in the strip and draws no line or change through it', async () => {
    st.ts = series(point('1-10', 0.4, true), drone('2-10', 0.8), point('2-20', 0.45, true), drone('3-10', 0.9));
    await show(<SatellitePage />);
    expect(drawn()).toEqual([0.4, 0.45]);
    expect(screen.getAllByText('درون')).toHaveLength(2);
    expect(screen.getByText('0.80')).toBeInTheDocument();
    expect(screen.getByText(/2 من درون في الشريط/)).toBeInTheDocument();
    expect(screen.queryByText(/للعرض فقط/)).not.toBeInTheDocument();
    expect(screen.getAllByText('+0.05')).toHaveLength(1);
    expect(screen.queryByText(/[+-]0\.[34]\d/)).not.toBeInTheDocument();
    // The pair it opens on is the satellite's; a drone's date can still be chosen.
    expect(st.compared.slice(-1)[0]).toEqual(['2026-01-10', '2026-02-20']);
    fireEvent.change(screen.getByLabelText(/إلى \(الأحدث\)/), { target: { value: '2026-03-10' } });
    expect(st.compared.slice(-1)[0]).toEqual(['2026-01-10', '2026-03-10']);
    expect(screen.getAllByRole('option', { name: '2026-03-10 (درون)' })).toHaveLength(2);
    expect(screen.getAllByTitle(/2026-03-10.*لا تُقارَن بصور القمر/)).toHaveLength(1);
  });

  it.each([
    [[point('1-10', 0.4), drone('2-10', 0.8), drone('3-10', 0.9)], ['2026-02-10', '2026-03-10']],
    [[drone('1-10', 0.8), point('2-10', 0.4), point('3-10', 0.5)], ['2026-02-10', '2026-03-10']],
    [[point('1-10', 0.4), drone('2-10', 0.8)], ['2026-01-10', '2026-02-10']],
  ])('opens on two dates of one camera when there are two', async (points, pair) => {
    st.ts = series(...points);
    await show(<SatellitePage />);
    expect(st.compared.slice(-1)[0]).toEqual(pair);
  });

  it('says a field has drone images only', async () => {
    st.ts = series(drone('1-10', 0.8), drone('2-10', 0.9));
    await show(<SatellitePage />);
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument();
    expect(screen.getByText(/لا صورة قمر معتمَدة بعد/)).toBeInTheDocument();
    expect(st.compared.slice(-1)[0]).toEqual(['2026-01-10', '2026-02-10']);
  });

  it('draws no line from refused images alone', async () => {
    st.ts = series(point('1-10', 0.4, false));
    await show(<SatellitePage />);
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument();
    expect(screen.getByText(/لا صورة معتمَدة بعد/)).toBeInTheDocument();
  });
});

describe('AnalyticsPage', () => {
  it('leaves refused images out of the trend', async () => {
    st.ts = series(point('1-10', 0.4), point('2-10', 0.1, false), point('3-10', 0.5));
    await show(<AnalyticsPage />);
    expect(drawn()).toEqual([0.4, 0.5]);
  });

  it('leaves drone images out of the trend', async () => {
    st.ts = series(point('1-10', 0.4), drone('2-10', 0.8), point('3-10', 0.5));
    await show(<AnalyticsPage />);
    expect(drawn()).toEqual([0.4, 0.5]);
  });
});

describe('SpatialIndicatorsPage', () => {
  it('shows a refused mean with its label, and classifies nothing by it', async () => {
    st.grid = grid(false);
    await show(<SpatialIndicatorsPage />);
    expect(screen.getByText('0.21')).toBeInTheDocument();
    expect(screen.getByText(/للعرض التشخيصيّ فقط/)).toBeInTheDocument();
    expect(screen.getAllByTestId('scale').map((s) => s.textContent)).toEqual(['null', 'null']);
    expect(screen.queryByText(/الحقل متجانس/)).not.toBeInTheDocument();
  });

  it('says that a mean comes from an older version of the image, not that its quality is low', async () => {
    st.grid = { ...grid(false), successor_unreadable: true };
    await show(<SpatialIndicatorsPage />);
    expect(screen.getByText('0.21')).toBeInTheDocument();
    expect(screen.getByText(/تعذّرت قراءة النسخة الأحدث/)).toBeInTheDocument();
    expect(screen.getByText(/⚠️ بيانات حقيقية/)).toBeInTheDocument();
    expect(screen.queryByText(/للعرض التشخيصيّ فقط/)).not.toBeInTheDocument();
  });

  it('classifies an approved mean as before', async () => {
    st.grid = grid(true);
    await show(<SpatialIndicatorsPage />);
    expect(screen.queryByText(/للعرض التشخيصيّ فقط/)).not.toBeInTheDocument();
    expect(screen.getAllByTestId('scale').map((s) => s.textContent)).toEqual(['0.21', '0.21']);
    expect(screen.getByText(/الحقل متجانس/)).toBeInTheDocument();
    expect(screen.getByText(/✅ بيانات حقيقية/)).toBeInTheDocument();
  });

  it.each([['drone', 'صورة درون', 'Sentinel-2'], [undefined, 'Sentinel-2', 'صورة درون']])(
    'names the camera the shown grid came from (%s)', async (camera, told, not) => {
      st.grid = { ...grid(true), grid_identity: { crs: 'EPSG:32638', transform: [10, 0, 0, 0, -10, 0], camera } };
      await show(<SpatialIndicatorsPage />);
      const line = screen.getByText(/بيانات حقيقية من/).textContent;
      expect(line).toContain(told);
      expect(line).not.toContain(not);
    });
});
