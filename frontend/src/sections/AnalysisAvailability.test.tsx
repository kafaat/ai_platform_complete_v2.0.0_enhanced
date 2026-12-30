import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import EconomicsDashboard from './EconomicsDashboard';
import FieldRanking from './FieldRanking';
import ProblemFields from './ProblemFields';

const api = vi.hoisted(() => ({
  useCostAnalytics: vi.fn(),
  useFarmSummary: vi.fn(),
  useAllFieldsNdvi: vi.fn(),
  useAlerts: vi.fn(),
  useDiseaseRisk: vi.fn(),
}));
vi.mock('../hooks/useApi', () => api);

const success = (data: unknown) => ({ data, isLoading: false, isError: false });
const pending = { isLoading: true, isError: false };
const failed = { isLoading: false, isError: true, error: { response: { status: 503 } } };
const zeroReading = { field_id: 'f1', field_name: 'حقل القمح', ndvi: 0, real_data: true };

beforeEach(() => {
  vi.clearAllMocks();
  for (const hook of Object.values(api)) hook.mockReturnValue(failed);
});
afterEach(cleanup);

describe('EconomicsDashboard', () => {
  it.each([pending, failed, success({ task_count: 2 })])(
    'keeps farm context but omits absent cost and cost per hectare (%j)', cost => {
      api.useCostAnalytics.mockReturnValue(cost);
      api.useFarmSummary.mockReturnValue(success({ fields_count: 17, total_area_ha: 3 }));
      render(<EconomicsDashboard />);
      expect(screen.getByText('17')).toBeDefined();
      expect(screen.queryByText('$0.00')).toBeNull();
      expect(screen.queryByText('التكلفة لكلّ هكتار')).toBeNull();
    },
  );

  it('preserves genuine zero cost even without the farm service', () => {
    api.useCostAnalytics.mockReturnValue(success({ total_usd: 0, task_count: 3, by_source: [] }));
    render(<EconomicsDashboard />);
    expect(screen.getAllByText('$0.00')).toHaveLength(2);
    expect(screen.getByText('3')).toBeDefined();
    expect(screen.getByText(/تعذّر تحميل سياق المزرعة/)).toBeDefined();
  });

  it('shows the actual source amount without inventing a share when total is missing', ({ onTestFinished }) => {
    // JSDOM lacks the ResizeObserver used by the optional Recharts plot.
    vi.stubGlobal('ResizeObserver', class { observe = vi.fn(); disconnect = vi.fn(); });
    onTestFinished(() => { vi.unstubAllGlobals(); });
    api.useCostAnalytics.mockReturnValue(success({ by_source: [{ source: 'maintenance', total_usd: 8 }] }));
    render(<EconomicsDashboard />);
    expect(screen.getByText('$8.00')).toBeDefined();
    expect(screen.queryByText('0%')).toBeNull();
    expect(screen.queryByText('$0.00')).toBeNull();
  });
});

describe('FieldRanking', () => {
  it('distinguishes an outage from an empty catalogue and keeps retry working', () => {
    const refetch = vi.fn();
    api.useAllFieldsNdvi.mockReturnValue({ ...failed, refetch });
    const view = render(<FieldRanking />);
    expect(screen.queryByText('0 حقل')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'إعادة المحاولة' }));
    expect(refetch).toHaveBeenCalledOnce();
    api.useAllFieldsNdvi.mockReturnValue(success({ fields: [] }));
    view.rerender(<FieldRanking />);
    expect(screen.getAllByText('0 حقل')).toHaveLength(2);
  });

  it.each([pending, success({}), success({ fields: [{ ...zeroReading, available: false }] })])(
    'does not report zero fields when data are missing (%j)', result => {
      api.useAllFieldsNdvi.mockReturnValue(result);
      render(<FieldRanking />);
      expect(screen.queryByText('0 حقل')).toBeNull();
      expect(screen.queryByText('0.00')).toBeNull();
    },
  );

  it('counts measured zero but excludes demo and unavailable readings', () => {
    api.useAllFieldsNdvi.mockReturnValue(success({ fields: [
      zeroReading, { field_id: 'f2', ndvi: 0.8, real_data: false }, { field_id: 'f3', ndvi: null },
    ] }));
    render(<FieldRanking />);
    expect(screen.getAllByText('1 حقل')).toHaveLength(2);
    expect(screen.getAllByText('0.00').length).toBeGreaterThan(0);
    expect(screen.queryByText('0.80')).toBeNull();
  });
});

describe('ProblemFields', () => {
  it('does not infer an all-clear from two unavailable sources or one empty source', () => {
    const view = render(<ProblemFields />);
    expect(screen.queryByText('0 حقل')).toBeNull();
    expect(screen.getByText(/تعذّر تحميل بيانات الحقول/)).toBeDefined();
    api.useAlerts.mockReturnValue(success([]));
    view.rerender(<ProblemFields />);
    expect(screen.queryByText('0 حقل')).toBeNull();
    expect(screen.queryByText('لا حقول بمشكلات.')).toBeNull();
    api.useAllFieldsNdvi.mockReturnValue(success({ fields: [{ ...zeroReading, ndvi: 1 }] }));
    view.rerender(<ProblemFields />);
    expect(screen.getAllByText('0 حقل')).toHaveLength(2);
  });

  it('keeps only open field alerts during NDVI failure and merges the recovered measurements once', () => {
    api.useAlerts.mockReturnValue(success([
      { field_id: 'f1', severity: 'critical', status: 'active' },
      { field_id: 'f1', severity: 'warning', status: 'acknowledged' },
      { field_id: 'f2', severity: 'critical', status: 'resolved' },
      { field_id: null, severity: 'critical', status: 'active' },
    ]));
    const view = render(<ProblemFields />);
    expect(screen.getByRole('status').textContent).toContain('NDVI');
    expect(screen.getByText('شدّة 1.60')).toBeDefined();
    expect(screen.getByText('2 تنبيهات')).toBeDefined();
    expect(screen.queryByText('حقل f2')).toBeNull();
    expect(api.useDiseaseRisk).toHaveBeenCalledWith('f1');
    api.useAllFieldsNdvi.mockReturnValue(success({ fields: [zeroReading] }));
    view.rerender(<ProblemFields />);
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByText('شدّة 2.60')).toBeDefined();
    expect(screen.getAllByText('1 حقل')).toHaveLength(2);
  });

  it.each([pending, failed])('retains measured zero NDVI and independent disease detail (%j)', alerts => {
    api.useAllFieldsNdvi.mockReturnValue(success({ fields: [zeroReading] }));
    api.useAlerts.mockReturnValue(alerts);
    render(<ProblemFields />);
    expect(screen.getByRole('status').textContent).toContain('التنبيهات');
    expect(screen.getByText('شدّة 1.00')).toBeDefined();
    expect(screen.getByText('0.00')).toBeDefined();
    expect(screen.getByText(/تعذّر تحميل مخاطر الأمراض/)).toBeDefined();
  });
});
