import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

const api = vi.hoisted(() => ({ calculateReservoirBoosterNetwork: vi.fn(), post: vi.fn(), scope: vi.fn<() => string | null>(() => null) }));
vi.mock('../services/api/client', () => ({ kongApi: { post: api.post } }));
vi.mock('../lib/authStorage', () => ({ getAuthScope: api.scope, getTenantId: () => 'tenant-a' }));
vi.mock('../hooks/useManagerConsole', () => ({ useCostCategories: () => ({ data: { supports_energy_lifecycle: true } }) }));
vi.mock('../services/api/irrigationNetworkCalculator', () => api);
vi.mock('../hooks/useAuth', () => ({ useTenantId: () => 'tenant-a', useAuthQueryIdentity: () => ['tenant-a','user-a','owner'] }));

import ReservoirBoosterNetworkCalculator from './ReservoirBoosterNetworkCalculator';

afterEach(() => { cleanup(); vi.clearAllMocks(); api.scope.mockReturnValue(null); });

describe('reservoir balance forecast', () => {
  it('sends explicit losses, renders server forecast and clears it on field change', async () => {
    api.calculateReservoirBoosterNetwork.mockResolvedValue({
      status: 'pass', machine_mode: 'none', selected_machines: [],
      reservoir_balance: {
        net_change_m3_h: -12, forecast_end_volume_m3: 6070,
        forecast_excess_inflow_m3: 0, forecast_shortfall_to_minimum_m3: 0,
      },
      booster: { requested_energy_kwh: 450 }, blocking_constraints: [], warnings: [], content_digest: 'synthetic',
    });
    const { rerender } = render(<ReservoirBoosterNetworkCalculator fieldId="a" />);
    fireEvent.change(screen.getByLabelText(/فاقد التبخر/), { target: { value: '1' } });
    fireEvent.change(screen.getByLabelText(/فاقد التسرب/), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'احسب الشبكة' }));
    expect(api.calculateReservoirBoosterNetwork).toHaveBeenCalledWith(expect.objectContaining({
      tenantId: 'tenant-a', fieldId: 'a', reservoirEvaporationM3h: 1, reservoirSeepageM3h: 2,
    }));
    expect(await screen.findByText('6070.00 م³')).toBeInTheDocument();
    expect(screen.getByText('450.00 kWh')).toBeInTheDocument();
    rerender(<ReservoirBoosterNetworkCalculator fieldId="b" />);
    expect(screen.queryByText('450.00 kWh')).not.toBeInTheDocument();
    expect(screen.queryByText('6070.00 م³')).not.toBeInTheDocument();
  });
});


describe('calculator to lifecycle owner route', () => {
  it('attaches the returned plan and clears the cost consumer when the design changes', async () => {
    api.scope.mockReturnValue('tenant-a:user-a');
    const plan = { basis: 'hourly_fixed_duty_planning', source_ref: 'synthetic:hour', unmet_m3: 0,
      required_tdh_m: 60, constraints: [], epanet_duty_inp: '', hours: [
        { at: '2026-11-01T00:00:00Z', pv_kw: 30, delivered_m3: 50, end_storage_m3: 100, spill_m3: 0, energy_used_kwh: 10 },
      ] };
    const result = { status: 'pass', machine_mode: 'selected', selected_machines: [{ field_id: 'a' }],
      selected_pivots: [{ field_id: 'a' }], reservoir_balance: { hourly_scenario: plan }, booster: {},
      blocking_constraints: [], warnings: [], content_digest: 'a'.repeat(64) };
    api.calculateReservoirBoosterNetwork.mockResolvedValue(result);
    api.post.mockResolvedValue({ data: {} });
    render(<ReservoirBoosterNetworkCalculator fieldId="a" seasonId="wheat" />);
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'center_pivot' } });
    fireEvent.click(screen.getByRole('button', { name: 'احسب الشبكة' }));
    const attach = await screen.findByRole('button', { name: 'تحميل قالب الأسعار وربط المحاكاة الحالية' });
    fireEvent.click(attach);
    const textarea = screen.getByLabelText('بنود الكميات والأسعار والافتراضات (JSON)') as HTMLTextAreaElement;
    const draft = JSON.parse(textarea.value);
    expect(draft.options[0].derived_from.periods[0]).toMatchObject({ result, represented_hours_per_year: 1 });
    expect(api.calculateReservoirBoosterNetwork).toHaveBeenCalledWith(expect.objectContaining({ authScope: 'tenant-a:user-a' }));
    draft.options[0].derived_from.periods[0].represented_hours_per_year = 8760;
    fireEvent.change(textarea, { target: { value: JSON.stringify(draft) } });
    fireEvent.click(screen.getByRole('button', { name: 'قارن تكاليف الطاقة' }));
    expect(api.post).not.toHaveBeenCalled();
    fireEvent.click(attach);
    fireEvent.click(screen.getByRole('button', { name: 'قارن تكاليف الطاقة' }));
    expect(api.post).toHaveBeenCalledWith('/api/v1/economics/feasibility', expect.objectContaining({ area_ha: 50,
      lifecycle_scenario: expect.objectContaining({ options: expect.arrayContaining([expect.objectContaining({ derived_from: expect.objectContaining({ periods: [expect.objectContaining({ result })] }) })]) }) }),
      { expectedAuthScope: 'tenant-a:user-a' });
    fireEvent.change(screen.getByLabelText(/فاقد التبخر/), { target: { value: '2' } });
    expect(screen.queryByRole('button', { name: 'تحميل قالب الأسعار وربط المحاكاة الحالية' })).toBeNull();
  });
});
