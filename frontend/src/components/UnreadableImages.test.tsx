// The service names the days whose image exists and cannot be read; until now no screen said so.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import UnreadableImages from './UnreadableImages';

const st = vi.hoisted(() => ({ veg: {} as unknown, raster: undefined as unknown }));
const idle = { data: undefined, isLoading: false, isError: false };
vi.mock('../hooks/useApi', () => ({
  useFieldTimeseries: () => ({ ...idle, data: st.raster }),
  useVegetationTimeseries: () => ({ data: st.veg, isLoading: false, isError: st.veg === undefined }),
  useDiseaseRisk: () => idle,
  useSeasons: () => idle,
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({
    options: [{ id: 'f1', name: 'حقل ١' }], fieldId: 'f1', setFieldId: vi.fn(), isLoading: false, isError: false,
  }),
}));
vi.mock('recharts', () => {
  const Nil = () => null;
  return {
    ResponsiveContainer: Nil, LineChart: Nil, Line: Nil, XAxis: Nil, YAxis: Nil,
    CartesianGrid: Nil, Tooltip: Nil,
  };
});
import AnalyzeCabin from '../sections/AnalyzeCabin';

const note = () => screen.queryByTestId('unreadable-images')?.textContent ?? null;
afterEach(cleanup);

describe('UnreadableImages', () => {
  it('names the days and says they are not in the series', () => {
    render(<UnreadableImages dates={['2026-10-02', '2026-10-07']} />);
    expect(note()).toContain('2026-10-02، 2026-10-07');
    expect(note()).toContain('قيمها ليست في السلسلة');
  });

  it('says how many more there are instead of listing them all', () => {
    const dates = Array.from({ length: 9 }, (_, i) => `2026-10-0${i + 1}`);
    render(<UnreadableImages dates={dates} />);
    expect(note()).toContain('2026-10-09');
    expect(note()).not.toContain('2026-10-01');
    expect(note()).toContain('و4 غيرها');
  });

  it.each([undefined, [], null, 'x', [7, '', 'not-a-date']])('says nothing without a named day (%s)', (dates) => {
    render(<UnreadableImages dates={dates} />);
    expect(note()).toBeNull();
  });

  it('stands beside the chart of the field', () => {
    st.veg = { timeseries: [{ date: '2026-10-05', ndvi: 0.5 }], count: 1, unreadable_dates: ['2026-10-02'] };
    const { rerender } = render(<AnalyzeCabin />);
    expect(note()).toContain('2026-10-02');
    st.veg = { timeseries: [{ date: '2026-10-05', ndvi: 0.5 }], count: 1, unreadable_dates: [] };
    rerender(<AnalyzeCabin />);
    expect(note()).toBeNull();
  });

  it('names the newest day when only the drawn series has an answer', () => {
    // The vegetation service refuses a reading whose newest image cannot be read.
    st.veg = undefined;
    st.raster = {
      field_id: 'f1', index: 'ndvi', available: true, real_data: true,
      points: [{ datetime: '2026-10-05', mean: 0.5 }], unreadable_dates: ['2026-10-07'],
    };
    render(<AnalyzeCabin />);
    expect(note()).toContain('2026-10-07');
  });

  it('does not call a day with a value on the chart a gap', () => {
    // The two answers are kept for different times, so the older one may still name the day.
    st.veg = { timeseries: [], count: 0, unreadable_dates: ['2026-10-02', '2026-10-01'] };
    st.raster = {
      field_id: 'f1', index: 'ndvi', available: true, real_data: true, unreadable_dates: [],
      points: [{ datetime: '2026-10-02T07:30:00Z', mean: 0.4 }],
    };
    render(<AnalyzeCabin />);
    expect(note()).toContain('2026-10-01');
    expect(note()).not.toContain('2026-10-02');
  });

  it('keeps the newest days of an unsorted list', () => {
    render(<UnreadableImages dates={['2026-10-06', '2026-10-01', '2026-10-05', '2026-10-04', '2026-10-03', '2026-10-02']} />);
    expect(note()).toContain('2026-10-02، 2026-10-03، 2026-10-04، 2026-10-05، 2026-10-06');
    expect(note()).not.toContain('2026-10-01');
  });

  it('names a day once when both series do', () => {
    render(<UnreadableImages dates={[['2026-10-07'], false, undefined, ['2026-10-07', '2026-10-02']]} />);
    expect(note()?.match(/2026-10-07/g)).toHaveLength(1);
  });
});
