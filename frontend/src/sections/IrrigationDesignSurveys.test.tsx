import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';

const api = vi.hoisted(() => ({ post: vi.fn(), user: 'user-A' }));
vi.mock('../services/api/client', () => ({ kongApi: { post: api.post } }));
vi.mock('../hooks/useAuth', () => ({
  useTenantId: () => 'tenant-A',
  useAuthQueryIdentity: () => ['tenant-A', api.user, 'owner'],
}));
vi.mock('../lib/authStorage', () => ({ getAuthScope: () => 'tenant-A:user-A' }));
vi.mock('../hooks/useManagerConsole', () => ({ useCostCategories: vi.fn() }));
vi.mock('../components/fieldview/EnergyLifecycleComparison', () => ({ default: () => null }));

import IrrigationEngineeringCalculator from './IrrigationEngineeringCalculator';
import ReservoirBoosterNetworkCalculator from './ReservoirBoosterNetworkCalculator';
import type { InteractiveCalculatorResult } from '../services/api/irrigationEngineeringCalculator';
import { DesignReports, designInputs, wellInputs } from './IrrigationDesignSurveys';

const signInAs = (user: string) => { api.user = user; };

beforeEach(() => {
  signInAs('user-A');
  api.post.mockReset();
});

const change = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } });
const basic = {
  status: 'degraded', content_digest: 'abc', warnings: [], blocking_constraints: [], calculations: {},
  water_demand: {}, hydraulics: {}, booster: {}, reservoir_balance: {}, machine_mode: 'none', selected_machines: [],
};

function enterWell() {
  const panel = screen.getByText('اختبار ضخ البئر 2').closest('details')!;
  const well = within(panel);
  fireEvent.click(well.getByText('اختبار ضخ البئر 2'));
  change(well.getByLabelText('مرجع اختبار الضخ'), 'log-B');
  change(well.getByLabelText(/مدة الاختبار/), '60');
  change(well.getByLabelText(/عمق الماء الساكن/), '0');
  change(well.getByLabelText(/عمق الماء أثناء الضخ/), '5');
  change(well.getByLabelText(/التصرف المقيس/), '75');
  return well;
}

describe('field irrigation engineering evidence', () => {
  it('sends surveys to the engineering API, displays its estimates and clears them on identity change', async () => {
    api.post.mockResolvedValue({ data: {
      ...basic,
      hydraulics: { drainage_design: { inputs: {
        source_ref: 'survey-A', k_above_m_day: 0.4, k_below_m_day: 1,
        equivalent_depth_m: 1.5, midpoint_head_m: 0.5, recharge_mm_day: 4,
      }, spacing_m: 40, execution_authorized: false } },
      water_demand: { fertigation_scenario: {
        recipe_ref: 'recipe-A', nitrogen_kg: 16, injection_fraction: 0.5, max_concentration_mg_l: 60, status: 'estimated', injection_water_m3: 222.22, concentration_mg_l: 72,
        whole_irrigation_average_mg_l: 36, exceeds_declared_limit: true, execution_authorized: false,
      } },
    } });
    const { rerender } = render(<IrrigationEngineeringCalculator fieldId="A" seasonId="winter" />);
    change(screen.getByLabelText('نظام الري للحساب'), 'drip');
    change(screen.getByLabelText('مرجع مسح الصرف'), 'survey-A');
    change(screen.getByLabelText(/التوصيل الهيدروليكي فوق/), '0.4');
    change(screen.getByLabelText(/التوصيل الهيدروليكي تحت/), '1');
    change(screen.getByLabelText(/العمق المكافئ للتباعد/), '1.5');
    change(screen.getByLabelText(/ارتفاع الماء فوق المصرف/), '0.5');
    change(screen.getByLabelText(/التغذية المطلوب/), '4');
    change(screen.getByLabelText('مرجع وصفة التسميد'), 'recipe-A');
    change(screen.getByLabelText(/كتلة النيتروجين/), '16');
    change(screen.getByLabelText(/حصة الحقن/), '50');
    change(screen.getByLabelText(/حد التركيز في الوصفة/), '60');
    fireEvent.click(screen.getByRole('button', { name: 'احسب الكمية والضغط' }));
    expect(api.post).toHaveBeenCalledWith('/api/v1/irrigation/engineering/interactive-calculate', expect.objectContaining({
      specification: expect.objectContaining({
        field_id: 'A', season_id: 'winter', tenant_id: 'tenant-A', execution_mode: 'recommendation_only', system_type: 'drip',
      }),
      drainage_design: {
        source_ref: 'survey-A', k_above_m_day: 0.4, k_below_m_day: 1,
        equivalent_depth_m: 1.5, midpoint_head_m: 0.5, recharge_mm_day: 4,
      },
      fertigation_scenario: { recipe_ref: 'recipe-A', nitrogen_kg: 16, injection_fraction: 0.5, max_concentration_mg_l: 60 },
    }));
    expect(await screen.findByText(/يتجاوز حد الوصفة/)).toBeInTheDocument();
    expect(screen.getByLabelText('نتيجة تصميم الصرف')).toHaveTextContent('survey-A');
    signInAs('user-B');
    rerender(<IrrigationEngineeringCalculator fieldId="A" seasonId="winter" />);
    expect(screen.queryByText(/يتجاوز حد الوصفة/)).toBeNull();
    expect(screen.getByLabelText('مرجع مسح الصرف')).toHaveValue('');
  });

  it.each([
    ['no limit was entered', { exceeds_declared_limit: null }, 'حد الوصفة غير متاح للمقارنة.', 'التركيز ضمن الحد المُدخل.'],
    ['no water is needed', { status: 'not_evaluated', reason: 'no_water_need' }, /لا احتياج للماء/, /على التنقيط فقط/],
    ['the system is not drip', { status: 'not_evaluated', reason: 'unsupported_system' }, /على التنقيط فقط/, /لا احتياج للماء/],
  ])('says what is not known when %s', (_name, changes, shown, hidden) => {
    const fertigation_scenario = {
      recipe_ref: 'r', nitrogen_kg: 16, injection_fraction: 0.5, max_concentration_mg_l: null, status: 'estimated',
      injection_water_m3: 222, concentration_mg_l: 72, whole_irrigation_average_mg_l: 36, execution_authorized: false, ...changes,
    };
    render(<DesignReports
      form={{ systemType: 'drip', 'recipe.source': 'r', 'recipe.nitrogen': '16', 'recipe.fraction': '50' }}
      result={{ ...basic, water_demand: { fertigation_scenario } } as unknown as Parameters<typeof DesignReports>[0]['result']}
    />);
    expect(screen.getByText(shown)).toBeInTheDocument();
    expect(screen.queryByText(hidden)).toBeNull();
  });

  it('keeps a legacy or mismatched response explicitly unevaluated', async () => {
    api.post.mockResolvedValue({ data: { ...basic, water_demand: { fertigation_scenario: {
      recipe_ref: 'other', status: 'estimated', exceeds_declared_limit: false, execution_authorized: false,
    } } } });
    render(<IrrigationEngineeringCalculator fieldId="A" />);
    change(screen.getByLabelText('مرجع وصفة التسميد'), 'expected');
    change(screen.getByLabelText(/كتلة النيتروجين/), '16');
    change(screen.getByLabelText(/حصة الحقن/), '75');
    fireEvent.click(screen.getByRole('button', { name: 'احسب الكمية والضغط' }));
    expect(await screen.findByText('نتيجة التسميد غير متاحة لهذه الوصفة.')).toBeInTheDocument();
    expect(screen.queryByText('التركيز ضمن الحد المُدخل.')).toBeNull();
  });

  it.each([false, true])('preserves the well slot and never infers sustainable flow (hourly=%s)', async hourly => {
    const reports = { pumping_tests: {
      'well:A:2': { source_ref: 'log-B', duration_min: 60, static_level_m: 0, pumping_level_m: 5, discharge_m3_h: 75, drawdown_m: 5, specific_capacity_m3_h_per_m: 15, sustainable_yield_m3_h: null },
    } };
    api.post.mockResolvedValue({ data: {
      ...basic, reservoir_balance: hourly ? { hourly_scenario: {
        ...reports, hours: [], unmet_m3: 0, required_tdh_m: 10, constraints: [], epanet_duty_inp: '',
      } } : reports,
    } });
    render(<ReservoirBoosterNetworkCalculator fieldId="A" />);
    const well = enterWell();
    fireEvent.click(screen.getByRole('button', { name: 'احسب الشبكة' }));
    const [url, payload] = api.post.mock.calls[0];
    expect(url).toBe('/api/v1/irrigation/engineering/network-calculate');
    expect(payload.wells[0]).not.toHaveProperty('pumping_test');
    expect(payload.wells[1]).toMatchObject({
      well_id: 'well:A:2', available_flow_m3_h: 80,
      pumping_test: { source_ref: 'log-B', duration_min: 60, static_level_m: 0, pumping_level_m: 5, discharge_m3_h: 75 },
    });
    expect(payload.wells[2]).not.toHaveProperty('pumping_test');
    expect(await screen.findByText(/السعة النوعية/)).toHaveTextContent('البئر 2 · log-B');
    expect(screen.getByText(/لا يثبت هذا الاختبار/)).toBeInTheDocument();
    change(well.getByLabelText(/التصرف المقيس/), '70');
    expect(screen.queryByText(/السعة النوعية/)).toBeNull();
  });

  it('blocks partial surveys, invalid measurements and negative drawdown', () => {
    expect(designInputs({})).toEqual({});
    expect(wellInputs({})).toBeUndefined();
    expect(() => designInputs({ 'drain.source': 'reference' })).toThrow();
    expect(() => designInputs({ 'recipe.source': 'r', 'recipe.fraction': '105', 'recipe.nitrogen': '2' })).toThrow();
    render(<ReservoirBoosterNetworkCalculator fieldId="A" />);
    const well = enterWell();
    change(well.getByLabelText(/عمق الماء الساكن/), '9');
    fireEvent.click(screen.getByRole('button', { name: 'احسب الشبكة' }));
    expect(screen.getByText(/يجب أن يزداد عمق الماء/)).toBeInTheDocument();
    expect(api.post).not.toHaveBeenCalled();
  });
});


it.each([
  { nitrogen_kg: 32 }, { injection_fraction: 0.25 }, { concentration_mg_l: null },
  { concentration_mg_l: 72 }, { max_concentration_mg_l: null }, { execution_authorized: true },
])('refuses a stale or contradictory within-limit claim %j', change => {
  const form = {
    systemType: 'drip', 'recipe.source': 'same', 'recipe.nitrogen': '16', 'recipe.fraction': '50', 'recipe.limit': '60',
  };
  const nutrient = {
    recipe_ref: 'same', nitrogen_kg: 16, injection_fraction: 0.5, max_concentration_mg_l: 60, status: 'estimated',
    injection_water_m3: 400, concentration_mg_l: 40, whole_irrigation_average_mg_l: 20,
    exceeds_declared_limit: false, execution_authorized: false,
  };
  const response = {
    ...basic, water_demand: { fertigation_scenario: { ...nutrient, ...change } },
  } as unknown as InteractiveCalculatorResult;
  render(<DesignReports result={response} form={form} />);
  expect(screen.getByText('نتيجة التسميد غير متاحة لهذه الوصفة.')).toBeInTheDocument();
  expect(screen.queryByText('التركيز ضمن الحد المُدخل.')).toBeNull();
});
