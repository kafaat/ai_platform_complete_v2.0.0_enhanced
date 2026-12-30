import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import AnalyzeCabin from './AnalyzeCabin';
import FieldTasksCabin from './FieldTasksCabin';
import ScoutingView from './ScoutingView';

type Query = { data?: unknown; isLoading?: boolean; isError?: boolean };
const state = vi.hoisted(() => ({
  tasks: {} as Query, raster: {} as Query, vegetation: {} as Query, disease: {} as Query,
  seasons: {} as Query, issues: {} as Query, guide: {} as Query, crop: 'قمح',
}));
vi.mock('../hooks/useApi', () => ({
  useTasks: () => state.tasks,
  useFieldTimeseries: () => state.raster,
  useVegetationTimeseries: () => state.vegetation,
  useDiseaseRisk: () => state.disease,
  useSeasons: () => state.seasons,
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => {
    const field = { id: 'f', name: 'الحقل الأول', crop: state.crop };
    return { options: [field], fieldId: field.id, field, setFieldId: vi.fn() };
  },
}));
vi.mock('../hooks/useScouting', () => ({
  useCropScoutingIssues: () => state.issues,
  useScoutingTaxonomy: () => state.guide,
}));
vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => children,
  LineChart: ({ data }: { data: { value: number }[] }) => <div data-testid="plot">{data[0].value}</div>,
  Line: () => null, XAxis: () => null, YAxis: () => null, CartesianGrid: () => null, Tooltip: () => null,
}));

beforeEach(() => {
  state.crop = 'قمح';
  state.tasks = state.raster = state.vegetation = state.disease =
    state.seasons = state.issues = state.guide = { isError: true };
});
afterEach(cleanup);

describe('Counts are available only for a returned collection', () => {
  it.each([
    ['loading', { isLoading: true }],
    ['unavailable', { isError: true }],
    ['missing list', { data: {} }],
  ] as const)('uses unknown counts for %s', (_, query) => {
    state.tasks = state.raster = state.vegetation = state.seasons = state.issues = state.guide = query;
    render(<><FieldTasksCabin /><AnalyzeCabin /><ScoutingView /></>);
    for (const unit of ['مهمّة', 'نقطة', 'موسم', 'ملاحظة']) {
      expect(screen.getByText('— ' + unit)).toBeInTheDocument();
      expect(screen.queryByText('0 ' + unit)).not.toBeInTheDocument();
    }
    expect(screen.queryAllByText('0')).toHaveLength(0);
    expect(screen.queryByText('لا مهام مُسجّلة بعد.')).not.toBeInTheDocument();
    expect(screen.queryByText('لا مواسم مُسجّلة لهذا الحقل.')).not.toBeInTheDocument();
  });

  it('keeps genuine empty totals, four task counts and two taxonomy counts', () => {
    state.tasks = { data: { tasks: [] } };
    state.vegetation = { data: { timeseries: [] } };
    state.seasons = { data: [] };
    state.issues = { data: { issues: [] } };
    state.guide = { data: { nutrient_guide: [] } };
    render(<><FieldTasksCabin /><AnalyzeCabin /><ScoutingView /></>);
    for (const unit of ['مهمّة', 'نقطة', 'موسم', 'ملاحظة']) {
      expect(screen.getByText('0 ' + unit)).toBeInTheDocument();
    }
    expect(screen.getAllByText('0')).toHaveLength(6);
    expect(screen.getByText('لا مهام مُسجّلة بعد.')).toBeInTheDocument();
  });

  it('shows a returned task and its zero cost', () => {
    state.tasks = { data: { tasks: [
      { task_id: 'a', task_type: 'فحص', status: 'pending', estimated_cost_usd: 0 },
    ] } };
    render(<FieldTasksCabin />);
    expect(screen.getByText('1 مهمّة')).toBeInTheDocument();
    expect(screen.getByText('$0')).toBeInTheDocument();
    expect(screen.getAllByText('0')).toHaveLength(3);
  });

  it.each(['raster', 'vegetation'] as const)('shows %s while the other source loads', (source) => {
    state.raster = state.vegetation = { isLoading: true };
    state[source] = { data: source === 'raster'
      ? { available: true, points: [{ datetime: '2026-02-01', mean: 0 }] }
      : { timeseries: [{ date: '2026-02-01', ndvi: 0 }] } };
    render(<AnalyzeCabin />);
    expect(screen.getByText('1 نقطة')).toBeInTheDocument();
    expect(screen.getByTestId('plot')).toHaveTextContent('0');
    expect(screen.getByText('— موسم')).toBeInTheDocument();
  });

  it('retains independent disease and season information when both series fail', () => {
    state.disease = { data: { risk_level: 'low' } };
    state.seasons = { data: [{ status: 'active', crops: ['البن'] }] };
    render(<AnalyzeCabin />);
    expect(screen.getByText('تعذّر تحميل السلسلة الزمنيّة.')).toBeInTheDocument();
    expect(screen.getByText('منخفضة')).toBeInTheDocument();
    expect(screen.getByText('1 موسم')).toBeInTheDocument();
    expect(screen.getByText('البن')).toBeInTheDocument();
  });

  it('keeps the nutrient guide available without a registered crop', () => {
    state.crop = '—';
    state.issues = {};
    state.guide = { data: { nutrient_guide: [{ code: 'fe', name_ar: 'نقص الحديد' }] } };
    render(<ScoutingView />);
    expect(screen.getByText('— ملاحظة')).toBeInTheDocument();
    expect(screen.queryByText('0')).not.toBeInTheDocument();
    expect(screen.getByText('نقص الحديد')).toBeInTheDocument();
  });

  it('keeps crop issues available during a nutrient guide failure', () => {
    state.issues = { data: { issues: [{ code: 'wheat.rust', name_ar: 'صدأ', category: 'disease' }] } };
    render(<ScoutingView />);
    expect(screen.getByText('1 ملاحظة')).toBeInTheDocument();
    expect(screen.getByText('صدأ')).toBeInTheDocument();
    expect(screen.getByText('تعذّر تحميل دليل العناصر.')).toBeInTheDocument();
  });
});
