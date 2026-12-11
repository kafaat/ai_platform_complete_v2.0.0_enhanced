import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PumpingCostScenarioCard from './PumpingCostScenarioCard';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), scope: vi.fn(), tenant: vi.fn() }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: mocks.tenant }));

vi.mock('../../services/api', () => ({ kongApi: { get: mocks.get } }));
vi.mock('../../hooks/useAuth', () => ({ useAuthStore: vi.fn() }));

function renderCard(fieldId?: string, activeSeasonId?: string | null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <PumpingCostScenarioCard areaHa={50} authScope="tenant-a:user-a" fieldId={fieldId} activeSeasonId={activeSeasonId} />
  </QueryClientProvider>);
  return client;
}

function fillGrid() {
  const fields = [
    ['مرجع التقدير', 'fixture:pivot-a'],
    ['الغلة المتوقعة (طن/هكتار)', '4'],
    ['سعر الطن المتوقع (عملة تقديرك)', '300'],
    ['حجم الضخ الموسمي (م³/هكتار)', '3000'],
    ['عمق البئر المستخدم في التقدير (م)', '100'],
    ['سعر الكهرباء (USD/kWh)', '0.2'],
    ['كفاءة الضخ (0–1)', '0.8'],
  ];
  for (const [label, value] of fields) fireEvent.change(screen.getByLabelText(label), { target: { value } });
  fireEvent.change(screen.getByLabelText('نوع المدخلات'), { target: { value: 'synthetic' } });
}

const submittedInputs = {
  pumped_m3_per_ha: 3000, well_depth_m: 100, pump_type: 'grid',
  grid_price_usd_per_kwh: 0.2, grid_efficiency: 0.8, input_basis: 'synthetic',
  source_ref: 'fixture:pivot-a',
};
const response = { data: { area_ha: 50, water_cost_scenario: {
  status: 'estimated', currency: 'USD', scope: 'well_pumping_only', included_in_feasibility: false,
  source_ref: submittedInputs.source_ref, input_basis: submittedInputs.input_basis,
  inputs: submittedInputs,
  estimate: { total_m3: 150000, cost_low_usd: 9195, cost_mid_usd: 10215, cost_high_usd: 12255 },
} } };
const scenarioResponse = (changes: Record<string, unknown>) => ({
  ...response.data, water_cost_scenario: { ...response.data.water_cost_scenario, ...changes },
});

describe('pumping cost scenario', () => {
  beforeEach(() => {
    mocks.get.mockReset().mockResolvedValue({ data: { supports_well_pumping_scenario: true } });
    mocks.post.mockReset();
    mocks.scope.mockReset().mockReturnValue('tenant-a:user-a');
    mocks.tenant.mockReset().mockReturnValue('tenant-a');
  });

  it.each(['legacy', 'unsupported', 'error'])('hides the form for a %s API', async (mode) => {
    if (mode === 'error') mocks.get.mockRejectedValue(new Error('unavailable'));
    else mocks.get.mockResolvedValue({ data: mode === 'legacy' ? { categories: [] } : { supports_well_pumping_scenario: false } });
    const client = renderCard();
    expect(screen.queryByRole('button', { name: 'احسب تكلفة الضخ' })).toBeNull();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('/api/v1/economics/cost-categories'));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole('button', { name: 'احسب تكلفة الضخ' })).toBeNull();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it('requires explicit values and displays a separate server estimate', async () => {
    mocks.post.mockResolvedValue(response);
    renderCard();
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    expect(mocks.post).not.toHaveBeenCalled();
    fillGrid();
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('10215'));
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/economics/feasibility', {
      area_ha: 50, yield_t_per_ha: 4, price_per_t: 300,
      water_cost_scenario: {
        pumped_m3_per_ha: 3000, well_depth_m: 100, pump_type: 'grid',
        grid_price_usd_per_kwh: 0.2, grid_efficiency: 0.8, input_basis: 'synthetic',
        source_ref: 'fixture:pivot-a',
      },
    }, { expectedAuthScope: 'tenant-a:user-a' });
    fireEvent.change(screen.getByLabelText('مصدر الطاقة'), { target: { value: 'solar' } });
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByLabelText('سعر الكهرباء (USD/kWh)')).toBeNull();
    expect(screen.getByLabelText(/قبل فاقد الغبار.*100 متر/)).toBeInTheDocument();
  });

  it.each([
    ['wrong field area', { ...response.data, area_ha: 180 }],
    ['wrong source', scenarioResponse({
      source_ref: 'fixture:pivot-b',
      inputs: { ...submittedInputs, source_ref: 'fixture:pivot-b' },
    })],
    ['wrong input basis', scenarioResponse({
      input_basis: 'operator_estimate',
      inputs: { ...submittedInputs, input_basis: 'operator_estimate' },
    })],
    ['wrong pump', scenarioResponse({ inputs: { ...submittedInputs, pump_type: 'diesel' } })],
    ['wrong well depth', scenarioResponse({ inputs: { ...submittedInputs, well_depth_m: 200 } })],
    ['wrong seasonal volume', scenarioResponse({ inputs: { ...submittedInputs, pumped_m3_per_ha: 4000 } })],
    ['missing input echo', scenarioResponse({ inputs: undefined })],
    ['extra input', scenarioResponse({ inputs: { ...submittedInputs, unsubmitted: 1 } })],
    ['stale failure', scenarioResponse({
      status: 'not_evaluated', estimate: undefined, source_ref: 'fixture:pivot-b',
    })],
  ])('withholds a response with %s even on the current request', async (_, data) => {
    mocks.post.mockResolvedValue({ data });
    renderCard();
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fillGrid();
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    await screen.findByRole('alert');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('accepts not_evaluated only when the subject matches', async () => {
    mocks.post.mockResolvedValue({ data: scenarioResponse({
      status: 'not_evaluated', estimate: undefined, reason: 'invalid scenario',
    }) });
    renderCard();
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fillGrid();
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    expect(await screen.findByRole('status')).toHaveTextContent('لم يكتمل تقييم تكلفة الضخ.');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([true, false])('renders the solar pricing-reference diagnostic without asserting capacity (available=%s)', async (available) => {
    const inputs = {
      pump_type: 'solar', input_basis: 'synthetic', source_ref: 'fixture:pivot-a',
      pumped_m3_per_ha: 1200, well_depth_m: 200, solar_capital_usd: 30000,
      solar_lifetime_years: 10, solar_maintenance_annual_pct: 0,
      solar_m3_per_year: 100000, solar_dust_derate_pct: 0.2,
    };
    mocks.post.mockResolvedValue({ data: scenarioResponse({
      source_ref: inputs.source_ref, inputs,
      estimate: {
        total_m3: 60000, cost_low_usd: 3150, cost_mid_usd: 4500, cost_high_usd: 6300,
        per_m3: { depletion_warning: true },
        solar_reference_comparison: available ? {
          status: 'exceeds_reference', annual_reference_m3: 40000,
          basis: 'dust_and_depth_adjusted_pricing_reference', capacity_verified: false,
        } : undefined,
      },
    }) });
    renderCard('pivot-a', 'wheat-a');
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fireEvent.change(screen.getByLabelText('مصدر الطاقة'), { target: { value: 'solar' } });
    fireEvent.change(screen.getByLabelText('نوع المدخلات'), { target: { value: 'synthetic' } });
    const fields = [
      ['مرجع التقدير', inputs.source_ref],
      ['الغلة المتوقعة (طن/هكتار)', '4'],
      ['سعر الطن المتوقع (عملة تقديرك)', '300'],
      ['حجم الضخ الموسمي (م³/هكتار)', '1200'],
      ['عمق البئر المستخدم في التقدير (م)', '200'],
      ['رأس المال (USD)', '30000'], ['العمر (سنوات)', '10'],
      ['الصيانة السنوية (كسر عشري)', '0'],
      ['حجم الضخ السنوي قبل فاقد الغبار عند عمق مرجعي 100 متر (م³)', '100000'],
      ['فاقد الغبار (كسر عشري)', '0.2'],
    ];
    for (const [label, value] of fields) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    const status = await screen.findByRole('status');
    expect(status).toHaveTextContent('لا يجيز الضخ');
    expect(status).toHaveTextContent(available ? 'يتجاوز حجم الضخ الموسمي المرجع السنوي' : 'مقارنة حجم الضخ بالمرجع السنوي غير متاحة');
    if (available) expect(status).toHaveTextContent('ليست قدرة مقاسة أو ميزانية سحب مشتركة');
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/economics/feasibility', {
      area_ha: 50, yield_t_per_ha: 4, price_per_t: 300, water_cost_scenario: inputs,
    }, { expectedAuthScope: 'tenant-a:user-a' });
  });

  it('does not submit after the authenticated scope changes', async () => {
    renderCard();
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fillGrid();
    mocks.scope.mockReturnValue('tenant-b:user-b');
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it.each(['edit', 'session change'])('discards a pending response after %s', async (change) => {
    let complete!: (value: typeof response) => void;
    mocks.post.mockReturnValue(new Promise(resolve => { complete = resolve; }));
    renderCard();
    await screen.findByRole('button', { name: 'احسب تكلفة الضخ' });
    fillGrid();
    fireEvent.click(screen.getByText('احسب تكلفة الضخ'));
    expect(mocks.post).toHaveBeenCalledTimes(1);
    if (change === 'edit') {
      fireEvent.change(screen.getByLabelText('مرجع التقدير'), { target: { value: 'fixture:pivot-b' } });
    } else {
      mocks.scope.mockReturnValue('tenant-b:user-b');
    }
    await act(async () => { complete(response); });
    expect(screen.queryByRole('status')).toBeNull();
  });
});

describe('field owner lifecycle linkage through the pumping card', () => {
  const digest = 'a'.repeat(64);
  const ownerSchedule = {
    tenant_id: 'tenant-a', field_id: 'pivot-a', season_id: 'wheat-a',
    facts_source: 'server_owned_canonical_truth', persistence_status: 'persisted',
    recommendation_only: true, execution_allowed: false, status: 'verified',
    schedule_digest: digest, horizon_hours: 24,
  };
  const action = 'احفظ توصية الحقل واربطها بالبدائل';

  beforeEach(() => {
    mocks.get.mockReset().mockResolvedValue({ data: {
      supports_well_pumping_scenario: true, supports_energy_lifecycle: true,
    } });
    mocks.post.mockReset();
    mocks.scope.mockReset().mockReturnValue('tenant-a:user-a');
    mocks.tenant.mockReset().mockReturnValue('tenant-a');
  });

  async function openLifecycle(season: string | null) {
    renderCard('pivot-a', season);
    fireEvent.click(await screen.findByText('مقارنة دورة حياة الشبكة والديزل والطاقة الشمسية'));
    fireEvent.click(screen.getByText('تحميل قالب إدخال الأسعار'));
    return screen.getByLabelText('بنود الكميات والأسعار والافتراضات (JSON)') as HTMLTextAreaElement;
  }

  it('passes field and active season to the owner before saving and links all three alternatives', async () => {
    mocks.post.mockResolvedValue({ data: ownerSchedule });
    const input = await openLifecycle('wheat-a');
    fireEvent.click(screen.getByText(action));
    await waitFor(() => {
      const linked = JSON.parse(input.value);
      expect(linked.expected_mpc_field_id).toBe('pivot-a');
      expect(linked.options).toHaveLength(3);
      for (const option of linked.options) {
        expect(option.annual_delivered_m3).toBeNull();
        expect(option.annual_energy_kwh).toBeNull();
        expect(option.derived_from.periods).toEqual([{
          source_kind: 'hourly_energy_aware_mpc', source_digest: digest,
          source_ref: `mpc:${digest}`, represented_hours_per_year: 24,
        }]);
      }
    });
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(mocks.post).toHaveBeenCalledWith(
      '/api/v1/fields/pivot-a/irrigation/mpc/hourly-recommendation',
      { horizon_hours: 24, persist: true, expected_season_id: 'wheat-a' },
      { expectedAuthScope: 'tenant-a:user-a' },
    );
  });

  it.each([
    { season_id: 'wheat-b' },
    { tenant_id: 'tenant-b' },
    { field_id: 'pivot-b' },
    { persistence_status: 'not_persisted' },
  ])('does not link mismatched owner evidence: %j', async (override) => {
    mocks.post.mockResolvedValue({ data: { ...ownerSchedule, ...override } });
    const input = await openLifecycle('wheat-a');
    const before = input.value;
    fireEvent.click(screen.getByText(action));
    await screen.findByRole('alert');
    expect(input.value).toBe(before);
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it('keeps manual comparison but offers no persisted recommendation without an active season', async () => {
    const input = await openLifecycle(null);
    expect(JSON.parse(input.value).options).toHaveLength(3);
    expect(screen.queryByText(action)).toBeNull();
    expect(screen.getByText('قارن تكاليف الطاقة')).toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
  });
});
