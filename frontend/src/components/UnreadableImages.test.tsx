// The service names the days whose image exists and cannot be read; until now no screen said so.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import UnreadableImages from './UnreadableImages';

const st = vi.hoisted(() => ({ veg: {} as unknown }));
const idle = { data: undefined, isLoading: false, isError: false };
vi.mock('../hooks/useApi', () => ({
  useFieldTimeseries: () => idle,
  useVegetationTimeseries: () => ({ data: st.veg, isLoading: false, isError: false }),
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

  it.each([undefined, [], null, 'x', [7, '']])('says nothing without a named day (%s)', (dates) => {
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
});
