import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import PlantingScenarioPanel from './PlantingScenarioPanel';

const post = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', () => ({ kongApi: { post } }));

afterEach(() => {
  cleanup();
  post.mockReset();
});

const change = (label: RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const click = (name: RegExp) => fireEvent.click(screen.getByRole('button', { name }));
const compare = () => click(/قارن الحالات/);

function start() {
  render(<QueryClientProvider client={new QueryClient()}><PlantingScenarioPanel /></QueryClientProvider>);
  fireEvent.click(screen.getByText('مقارنة سيناريوهات الزراعة'));
  post.mockResolvedValue({ data: {
    display_only: true, decision: 'HOLD',
    comparison: [{ crop: 'wheat', status: 'UNKNOWN', missing: ['stage_risk'] }],
  } });
}

function field() {
  change(/مصدر البيانات/, 'synthetic');
  change(/مساحة الحقل/, '1.5');
  change(/تاريخ الزراعة/, '2027-11-02');
  change(/متوسط الحرارة/, '20');
  change(/ET0/, '5');
  change(/المطر الفعّال/, '0');
  change(/حموضة التربة/, '7');
  change(/ملوحة التربة ECe/, '1');
  change(/المخزون الأولي/, '0');
  change(/سعة التخزين/, '30');
  change(/نسبة الغسيل/, '0');
  change(/طريقة الري/, 'rainfed');
}

function pump() {
  change(/طريقة الري/, 'irrigated');
  change(/تصريف المضخة/, '120');
  change(/قدرة الشبكة/, '130');
  change(/ساعات الضخ/, '12');
  change(/الحصة الموسمية/, '300000');
  change(/كفاءة الري/, '85');
}

it('requires explicit inputs, keeps unreviewed cases unknown and clears results on edits and mode changes', async () => {
  start();
  compare();
  expect(post).not.toHaveBeenCalled();
  expect(screen.getByText(/افتراض.*ثابت/)).toBeTruthy();
  field();
  compare();
  expect(await screen.findByText(/يلزم التحقّق من · مخاطر/)).toBeTruthy();
  expect(post).toHaveBeenCalledWith('/api/v1/crop-suitability', {
    ph: 7, ec_dsm: 1, irrigated: false, temp_mean_c: 20,
    scenario: {
      area_ha: 1.5, start_date: '2027-11-02', initial_store_mm: 0, storage_mm: 30,
      root_zone_confirmed: false, source_ref: 'synthetic', leaching_fraction: 0, goal: 'water',
      cases: [{ crop: 'wheat', risk_review: 'unknown' }, { crop: 'barley', risk_review: 'unknown' }],
      days: Array.from({ length: 120 }, () => ({ et0_mm: 5, effective_rain_mm: 0 })),
    },
  }, expect.objectContaining({ signal: expect.anything() }));
  change(/مساحة الحقل/, '2');
  expect(screen.queryByText(/يلزم التحقّق من/)).toBeNull();
  compare();
  expect(await screen.findByText(/يلزم التحقّق من/)).toBeTruthy();
  expect(post.mock.calls[1][1].scenario.area_ha).toBe(2);
  click(/JSON/);
  expect(screen.queryByText(/يلزم التحقّق من/)).toBeNull();
  expect(screen.getByLabelText(/طلب المقارنة بصيغة JSON/)).toBeTruthy();
  click(/العودة إلى النموذج/);
  expect(screen.getByDisplayValue('2')).toBeTruthy();
  expect(screen.queryByText(/يلزم التحقّق من/)).toBeNull();
});

it('posts measured quality separately from crop limits and maps a leap-day pump outage to its local date', async () => {
  start();
  field();
  pump();
  change(/يوم توقف الضخ/, '2028-02-29');
  change(/ملوحة ماء الري/, '1.2');
  change(/SAR/, '1');
  change(/البورون في الماء/, '0.1');
  change(/الكلوريد في الماء/, '25');
  change(/ملوحة السطح/, '1.1');
  fireEvent.click(screen.getByLabelText(/قياس.*منطقة الجذور/));
  change(/كفاية الصرف/, 'yes');
  change(/نسبة الغسيل/, '5');
  change(/صنف القمح/, 'wheat_aziz');
  change(/صنف الشعير/, 'barley_bakkur');
  change(/مخاطر القمح/, 'clear');
  change(/مخاطر الشعير/, 'blocked');
  change(/حد ملوحة الماء للقمح/, '2');
  change(/حد البورون للقمح/, '1');
  change(/حد الكلوريد للقمح/, '50');
  change(/حد ملوحة الماء للشعير/, '3');
  change(/هدف المقارنة/, 'return_per_m3');
  change(/رمز العملة/, 'yer');
  change(/تكلفة الضخ/, '0.1');
  change(/مبيعات القمح/, '1000');
  change(/تكاليف القمح/, '100');
  change(/مبيعات الشعير/, '900');
  change(/تكاليف الشعير/, '80');
  compare();
  expect(await screen.findByText(/معلّق/)).toBeTruthy();
  const { irrigated, scenario } = post.mock.calls[0][1];
  expect(irrigated).toBe(true);
  expect(scenario).toMatchObject({
    surface_ece_ds_m: 1.1, drainage_verified: true, root_zone_confirmed: true, leaching_fraction: 0.05,
    currency: 'YER', goal: 'return_per_m3', energy_per_m3: 0.1,
    supply: { flow_m3_h: 120, network_m3_h: 130, hours_per_day: 12, seasonal_m3: 300000,
      efficiency: 0.85, ecw_ds_m: 1.2, sar: 1, boron_mg_l: 0.1, chloride_mg_l: 25 },
  });
  expect(scenario.cases).toEqual([
    { crop: 'wheat', variety_id: 'wheat_aziz', risk_review: 'clear', max_ecw_ds_m: 2,
      max_boron_mg_l: 1, max_chloride_mg_l: 50, sales_per_ha: 1000, costs_per_ha: 100 },
    { crop: 'barley', variety_id: 'barley_bakkur', risk_review: 'blocked', max_ecw_ds_m: 3,
      sales_per_ha: 900, costs_per_ha: 80 },
  ]);
  expect(scenario.days).toHaveLength(120);
  expect(scenario.days[118]).not.toHaveProperty('pumping_hours');
  expect(scenario.days[119].pumping_hours).toBe(0);
  change(/يوم توقف الضخ/, '');
  change(/هدف المقارنة/, 'profit');
  change(/مخاطر الشعير/, 'clear');
  change(/حد البورون للشعير/, '1');
  change(/حد الكلوريد للشعير/, '50');
  post.mockResolvedValueOnce({ data: {
    display_only: true, decision: 'HOLD', goal: 'profit', comparison_order: [0, 1],
    comparison: [{ crop: 'wheat', status: 'CONDITIONAL' }, { crop: 'barley', status: 'CONDITIONAL' }],
  } });
  compare();
  expect(await screen.findByText(/ترتيب الحالات المشروطة.*wheat.*barley/)).toBeTruthy();
  expect(screen.getByText(/معلّق/)).toBeTruthy();
  expect(post.mock.calls[1][1].scenario.goal).toBe('profit');
  change(/طريقة الري/, 'rainfed');
  change(/هدف المقارنة/, 'water');
  compare();
  expect(await screen.findByText(/معلّق/)).toBeTruthy();
  const next = post.mock.calls[2][1].scenario;
  expect(next).not.toHaveProperty('supply');
  expect(next).not.toHaveProperty('currency');
  expect(next.days[119]).not.toHaveProperty('pumping_hours');
  expect(next.cases[0]).not.toHaveProperty('max_ecw_ds_m');
  expect(next.cases[0]).not.toHaveProperty('sales_per_ha');
});

it('refuses impossible storage, missing pump inputs, invalid fractions and dates outside the season', () => {
  start();
  field();
  change(/المخزون الأولي/, '35');
  compare();
  expect(screen.getByRole('alert').textContent).toContain('المخزون');
  change(/المخزون الأولي/, '0');
  change(/نسبة الغسيل/, '100');
  compare();
  change(/نسبة الغسيل/, '0');
  change(/طريقة الري/, 'irrigated');
  compare();
  pump();
  change(/يوم توقف الضخ/, '2028-03-01');
  compare();
  change(/يوم توقف الضخ/, '');
  change(/ساعات الضخ/, '25');
  compare();
  expect(post).not.toHaveBeenCalled();
});

it('ignores a late response from a previous field area after a fresh comparison', async () => {
  start();
  field();
  let resolve!: (value: unknown) => void;
  const delayed = new Promise(done => { resolve = done; });
  post.mockReturnValueOnce(delayed);
  compare();
  expect(await screen.findByText(/جارٍ إعداد المقارنة/)).toBeTruthy();
  change(/مساحة الحقل/, '2');
  compare();
  expect(await screen.findByText(/يلزم التحقّق من/)).toBeTruthy();
  await act(async () => {
    resolve({ data: {
      display_only: true, decision: 'HOLD', source_ref: 'previous area',
      comparison: [{ crop: 'wheat', status: 'CONDITIONAL' }],
    } });
    await delayed;
  });
  expect(screen.queryByText('previous area')).toBeNull();
  expect(screen.getByText(/يلزم التحقّق من/)).toBeTruthy();
});

const scope = { fieldId: 'F1', seasonId: 'S1', expectedAuthScope: '["tenant","actor"]' };
const useEvidence = () => screen.getByRole('checkbox', { name: /تحاليل الحقل/ }) as HTMLInputElement;
const evidence = {
  field_id: 'F1', season_id: 'S1', area_ha: 3,
  sowing_date: '2027-11-02', season_end: '2028-02-29', irrigation_type: 'drip',
  surface: { status: 'AVAILABLE', value: 1.25, basis: 'complete', result_id: 'soil-17', sampled_on: '2027-10-25', depth_from_cm: 0, depth_to_cm: 25 },
  water: { status: 'AVAILABLE', samples: [{ water_source_id: 'well-9', water_quality_sample_id: 'assay-21', sampled_at: '2027-10-24T12:00:00Z' }], values: { ecw_ds_m: 1.5, sar: 0, boron_mg_l: 0.1, chloride_mg_l: 25 } },
};
function ownerResponse(field_evidence: unknown) {
  return { data: {
    display_only: true, decision: 'HOLD', field_evidence,
    comparison: [{ crop: 'wheat', status: 'UNKNOWN', missing: ['owner_area', 'owner_surface', 'owner_water'] }],
  } };
}

function mountedScope() {
  const client = new QueryClient();
  const panel = (props = scope) =>
    <QueryClientProvider client={client}><PlantingScenarioPanel {...props} /></QueryClientProvider>;
  const { rerender } = render(panel());
  fireEvent.click(screen.getByText('مقارنة سيناريوهات الزراعة'));
  return { client, swap: (change: Partial<typeof scope>) => rerender(panel({ ...scope, ...change })) };
}

it('only reads the selected field after opt-in and submit, excluding manual assays without dropping reviewer limits', async () => {
  const { client } = mountedScope();
  field();
  pump();
  change(/ملوحة السطح/, '7');
  change(/ملوحة ماء الري/, '5');
  change(/حد ملوحة الماء للقمح/, '2');
  expect(useEvidence().checked).toBe(false);
  fireEvent.click(useEvidence());
  expect(screen.queryByLabelText(/ملوحة السطح|ملوحة ماء الري|SAR|البورون في الماء|الكلوريد في الماء/)).toBeNull();
  expect(post).not.toHaveBeenCalled();
  post.mockResolvedValueOnce(ownerResponse(evidence));
  compare();
  expect(await screen.findByText(/ملوحة السطح.*1.25/)).toBeTruthy();
  expect(screen.getByText(/المساحة المسجّلة.*3.00/)).toBeTruthy();
  expect(screen.getByText(/ملوحة الماء.*1.50/)).toBeTruthy();
  expect(screen.getByText(/SAR.*0.00/)).toBeTruthy();
  for (const id of ['soil-17', '2027-10-25', 'well-9', 'assay-21', '2027-10-24T12:00:00Z']) {
    expect(screen.getByText(id)).toBeTruthy();
  }
  expect(screen.getByText(/البورون.*0.10/)).toBeTruthy();
  expect(screen.getByText(/الكلوريد.*25.00/)).toBeTruthy();
  const [, body, options] = post.mock.calls[0];
  expect(options.expectedAuthScope).toBe(scope.expectedAuthScope);
  expect(body.owner_scope).toEqual({ field_id: 'F1', season_id: 'S1' });
  expect(body).toMatchObject({ ph: 7, ec_dsm: 1, irrigated: true });
  expect(body.scenario).not.toHaveProperty('surface_ece_ds_m');
  expect(body.scenario.supply).toStrictEqual({
    flow_m3_h: 120, network_m3_h: 130, hours_per_day: 12, seasonal_m3: 300000, efficiency: 0.85,
  });
  expect(body.scenario.cases[0].max_ecw_ds_m).toBe(2);
  expect(client.getQueryCache().getAll()).toHaveLength(0);
  expect(client.getMutationCache().getAll()).toHaveLength(0);
  fireEvent.click(useEvidence());
  expect(screen.queryByText(/ملوحة السطح.*1.25/)).toBeNull();
  expect(screen.getByLabelText(/ملوحة السطح/)).toBeTruthy();
});

it('keeps unavailable tests distinct from zero and refuses evidence for a different season', async () => {
  mountedScope();
  field();
  pump();
  fireEvent.click(useEvidence());
  post.mockResolvedValueOnce(ownerResponse({
    ...evidence, area_ha: null, surface: { status: 'BLOCKED', value: null },
    water: { status: 'CONFLICT', values: {} },
  })).mockResolvedValueOnce(ownerResponse({ ...evidence, season_id: 'S2' }));
  compare();
  expect(await screen.findByText(/ملوحة السطح.*محجوب/)).toBeTruthy();
  expect(screen.getByText(/تحليل الماء.*متعارض/)).toBeTruthy();
  expect(screen.getByText(/يلزم التحقّق من.*مساحة الحقل.*ملوحة السطح.*ماء الري/)).toBeTruthy();
  expect(screen.queryByText(/0\.00/)).toBeNull();
  change(/مساحة الحقل/, '2');
  compare();
  expect(await screen.findByText(/تعذّرت المقارنة/)).toBeTruthy();
  expect(screen.queryByText(/ملوحة السطح.*1.25/)).toBeNull();
});

it.each([{ fieldId: 'F2' }, { seasonId: 'S2' }, { expectedAuthScope: '["tenant","other"]' },
  { expectedAuthScope: '["other","actor"]' }])('discards late results and opt-in when changing %j', async next => {
  const { swap } = mountedScope();
  field();
  fireEvent.click(useEvidence());
  let resolve!: (value: unknown) => void;
  const delayed = new Promise(done => { resolve = done; });
  post.mockReturnValueOnce(delayed);
  compare();
  const [, body, options] = post.mock.calls[0];
  expect(body.scenario).not.toHaveProperty('supply');
  expect(body.scenario).not.toHaveProperty('surface_ece_ds_m');
  swap(next);
  expect(options.signal.aborted).toBe(true);
  await act(async () => { resolve(ownerResponse(evidence)); await delayed; });
  fireEvent.click(screen.getByText('مقارنة سيناريوهات الزراعة'));
  expect(useEvidence().checked).toBe(false);
  expect(screen.queryByText(/ملوحة السطح.*1.25/)).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
});

it('rejects a pasted owner scope even following a guided opt-in and requires a complete parent context', () => {
  const { swap } = mountedScope();
  fireEvent.click(useEvidence());
  click(/JSON/);
  change(/طلب المقارنة بصيغة JSON/, JSON.stringify({
    ph: 7, ec_dsm: 1, owner_scope: { field_id: 'F2', season_id: 'S2' },
    scenario: { cases: [{ crop: 'wheat' }], days: [{ et0_mm: 5, effective_rain_mm: 0 }] },
  }));
  compare();
  expect(screen.getByRole('status').textContent).toContain('owner_scope');
  expect(post).not.toHaveBeenCalled();
  click(/العودة إلى النموذج/);
  expect(useEvidence().checked).toBe(false);
  for (const change of [{ seasonId: '' }, { fieldId: '' }, { expectedAuthScope: '' }]) {
    swap(change);
    fireEvent.click(screen.getByText('مقارنة سيناريوهات الزراعة'));
    expect(screen.queryByRole('checkbox', { name: /تحاليل الحقل/ })).toBeNull();
  }
});

it('keeps owner reads off for manual submissions and shows the registered dates and irrigation conflict after opt-in', async () => {
  const { swap } = mountedScope();
  field();
  post.mockResolvedValueOnce({ data: {
    display_only: true, decision: 'HOLD', comparison: [{ crop: 'wheat', status: 'UNKNOWN' }],
  } }).mockResolvedValueOnce({ data: {
    display_only: true, decision: 'HOLD',
    field_evidence: { ...evidence, water: undefined, sowing_date: '2027-11-03',
      surface: { status: 'UNKNOWN', value: null, basis: 'zone_only' } },
    comparison: [{ crop: 'wheat', status: 'CONFLICT', conflicts: ['owner_season'] }],
  } });
  compare();
  expect(await screen.findByText(/معلّق/)).toBeTruthy();
  expect(post.mock.calls[0][1]).not.toHaveProperty('owner_scope');
  fireEvent.click(useEvidence());
  compare();
  expect(await screen.findByText(/تعارض · تواريخ الموسم أو طريقة الري/)).toBeTruthy();
  expect(screen.getByText('2027-11-03')).toBeTruthy();
  expect(screen.getByText(/طريقة الري المسجّلة · تنقيط/)).toBeTruthy();
  expect(screen.getByText(/العينة تخص منطقة واحدة/)).toBeTruthy();
  expect(screen.queryByText(/تحليل الماء ·/)).toBeNull();
  swap({ expectedAuthScope: '["tenant","other"]' });
  expect(screen.queryByText('2027-11-03')).toBeNull();
});
