import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import FertilizerQuoteCard from './FertilizerQuoteCard';
import FertilizerScenarioCard from './FertilizerScenarioCard';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(), capabilities: vi.fn(), identity: vi.fn(), nutrient: vi.fn(), cropIndex: vi.fn() }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope }));
vi.mock('../../hooks/useManagerConsole', () => ({ useCostCategories: mocks.capabilities }));
vi.mock('../../hooks/useAuth', () => ({ useAuthQueryIdentity: mocks.identity, useTenantId: () => mocks.identity()?.[0] }));
vi.mock('../../hooks/useWaterFieldOps', () => ({ useNutrient4rPlan: mocks.nutrient }));
vi.mock('../../hooks/useApi', () => ({ useCropCardsIndex: mocks.cropIndex }));

const planning = {
  input_basis: 'synthetic' as const, nutrient_basis: 'N' as const,
  source_ref: 'fixture:wheat/pivot-a/season-1',
  target_yield_t_ha: 6, uptake_kg_per_t: 25, soil_supply_kg_ha: 30,
  fertilizer_grade_pct: 46, use_efficiency: 0.75,
};
const scope = 'tenant-a:user-a';
const requestQuote = { planning, currency: 'YER', unit_price_per_kg: 2, quote_ref: 'fixture:quote' };
const quote = {
  status: 'estimated', scope: 'one_commercial_fertilizer_product',
  quantity_basis: 'rounded_4r_product_kg_ha_times_caller_area',
  inputs: { area_ha: 50, ...requestQuote }, currency: 'YER',
  source_ref_verified: false, quote_verified: false, lab_supported: false,
  local_compliance_evaluated: false, execution_authorized: false,
  included_in_feasibility: false, included_in_lifecycle: false,
  estimate: { crop_demand_kg_ha: 150, net_nutrient_kg_ha: 120, nutrient_to_apply_kg_ha: 160, product_kg_ha: 347.83 },
  product_kg: 17391.5, quoted_cost: 34783, source_digest: 'a'.repeat(64),
};
const response = { data: { fertilizer_cost_scenario: quote } };
function fill() {
  for (const [label, value] of [
    ['المساحة المفترضة (هكتار)', '50'], ['سعر شراء كيلو السماد', '2'],
    ['سعر بيع طن المحصول (لعقد الجدوى فقط)', '300'],
    ['عملة عرض السعر (رمز من ثلاثة أحرف)', 'YER'], ['مرجع عرض سعر السماد', 'fixture:quote'],
  ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
const button = () => screen.getByRole('button', { name: 'احسب تكلفة السماد على الخادم' });
const display = () => screen.queryByLabelText('عرض سعر الخادم');
function mount() { render(<FertilizerQuoteCard planning={planning} estimate={quote.estimate} authScope={scope} />); }

describe('server fertilizer procurement quote', () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.scope.mockReset().mockReturnValue(scope);
    mocks.capabilities.mockReset().mockReturnValue({ data: { supports_fertilizer_cost_scenario: true } });
  });
  it('does not expose the consumer on a legacy server', () => {
    mocks.capabilities.mockReturnValue({ data: {} });
    mount();
    expect(screen.queryByRole('button')).toBeNull();
  });
  it('requires explicit inputs and posts the existing 4R scenario unchanged', async () => {
    mocks.post.mockResolvedValue(response);
    mount();
    fireEvent.click(button());
    expect(mocks.post).not.toHaveBeenCalled();
    fill();
    fireEvent.click(button());
    await waitFor(() => expect(display()).not.toBeNull());
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/economics/feasibility', {
      area_ha: 50, yield_t_per_ha: 6, price_per_t: 300, fertilizer_cost_scenario: requestQuote,
    }, { expectedAuthScope: scope });
    expect(screen.getByText('تكلفة الشراء (YER)')).toBeInTheDocument();
    expect(screen.getByText('a'.repeat(64))).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('سعر شراء كيلو السماد'), { target: { value: '3' } });
    expect(display()).toBeNull();
  });
  it.each([
    { included_in_lifecycle: true }, { execution_authorized: true },
    { quote_verified: true }, { inputs: { ...quote.inputs, area_ha: 51 } },
    { inputs: { ...quote.inputs, planning: { ...planning, soil_supply_kg_ha: 0 } } },
    { source_digest: 'invalid' },
    { product_kg: quote.product_kg + 1, quoted_cost: (quote.product_kg + 1) * 2 },
    { quoted_cost: quote.quoted_cost + 1 },
    { estimate: { ...quote.estimate, product_kg_ha: 348 }, product_kg: 17400, quoted_cost: 34800 },
  ])('rejects a response with changed evidence or authority: %o', async (change) => {
    mocks.post.mockResolvedValue({ data: { fertilizer_cost_scenario: { ...quote, ...change } } });
    mount();
    fill();
    fireEvent.click(button());
    await screen.findByRole('alert');
    expect(display()).toBeNull();
  });
  it('does not submit with a different authenticated scope', () => {
    mount();
    fill();
    mocks.scope.mockReturnValue('tenant-b:user-b');
    fireEvent.click(button());
    expect(mocks.post).not.toHaveBeenCalled();
  });
  it.each(['edit', 'session change'])('discards an in-flight response after %s', async change => {
    let resolve!: (value: typeof response) => void;
    mocks.post.mockReturnValue(new Promise(r => { resolve = r; }));
    mount();
    fill();
    fireEvent.click(button());
    if (change === 'edit') fireEvent.change(screen.getByLabelText('مرجع عرض سعر السماد'), { target: { value: 'other' } });
    else mocks.scope.mockReturnValue('tenant-b:user-b');
    await act(async () => { resolve(response); });
    expect(display()).toBeNull();
  });
});

// Render the real parent workspace, not just the isolated quote child. Only
// the auth and HTTP boundaries are substituted; this is not a live API proof.
describe('parent 4R workspace to procurement consumer', () => {
  beforeEach(() => {
    mocks.cropIndex.mockReset().mockReturnValue({ data: { crops: [] } });
    mocks.post.mockReset().mockResolvedValue(response);
    mocks.scope.mockReset().mockReturnValue(scope);
    mocks.identity.mockReset().mockReturnValue(['tenant-a', 'user-a', 'owner']);
    mocks.capabilities.mockReset().mockReturnValue({ data: { supports_fertilizer_cost_scenario: true } });
    mocks.nutrient.mockReset().mockImplementation((req) => ({
      data: req ? { fertilizer_scenario: { ...quote, inputs: req.fertilizer_scenario } } : undefined,
    }));
  });
  function estimate() {
    for (const [label, value] of [
      ['مرجع الافتراضات', planning.source_ref],
      ['الغلة المستهدفة (طن/هكتار)', '6'],
      ['امتصاص المغذي (كغ/طن)', '25'],
      ['إمداد التربة (كغ/هكتار)', '30'],
      ['تركيز المغذي في المنتج (%)', '46'],
      ['كفاءة الاستخدام (0.1–1)', '0.75'],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    fireEvent.click(screen.getByRole('button', { name: 'احسب التقدير على الخادم' }));
  }
  it.each([
    ['tenant', ['tenant-b', 'user-a', 'owner'], 'tenant-b:user-a'],
    ['account', ['tenant-a', 'user-b', 'owner'], 'tenant-a:user-b'],
    ['role', ['tenant-a', 'user-a', 'viewer'], scope],
  ] as const)('clears assumptions and the displayed quote on %s change', async (_kind, identity, nextScope) => {
    const { rerender } = render(<FertilizerScenarioCard />);
    expect(screen.queryByRole('button', { name: 'احسب تكلفة السماد على الخادم' })).toBeNull();
    estimate();
    expect(mocks.nutrient).toHaveBeenLastCalledWith({ fertilizer_scenario: planning }, null);
    fill();
    fireEvent.click(button());
    await waitFor(() => expect(display()).not.toBeNull());
    expect(mocks.post).toHaveBeenCalledTimes(1);
    mocks.identity.mockReturnValue(identity);
    mocks.scope.mockReturnValue(nextScope);
    rerender(<FertilizerScenarioCard />);
    expect(display()).toBeNull();
    expect(screen.queryByRole('button', { name: 'احسب تكلفة السماد على الخادم' })).toBeNull();
    expect(screen.getByLabelText('مرجع الافتراضات')).toHaveValue('');
  });
  it('invalidates an existing quote when the same scenario returns a changed estimate', async () => {
    const { rerender } = render(<FertilizerScenarioCard />);
    estimate();
    fill();
    fireEvent.click(button());
    await waitFor(() => expect(display()).not.toBeNull());
    mocks.nutrient.mockImplementation(req => ({
      data: req ? { fertilizer_scenario: {
        ...quote, inputs: req.fertilizer_scenario,
        estimate: { ...quote.estimate, product_kg_ha: 348 },
      } } : undefined,
    }));
    rerender(<FertilizerScenarioCard />);
    expect(display()).toBeNull();
    fill();
    fireEvent.click(button());
    await screen.findByRole('alert');
    expect(display()).toBeNull();
  });
  it('removes the quote when a soil assumption changes', async () => {
    render(<FertilizerScenarioCard />);
    estimate();
    fill();
    fireEvent.click(button());
    await waitFor(() => expect(display()).not.toBeNull());
    fireEvent.change(screen.getByLabelText('إمداد التربة (كغ/هكتار)'), { target: { value: '50' } });
    expect(display()).toBeNull();
    expect(screen.queryByRole('button', { name: 'احسب تكلفة السماد على الخادم' })).toBeNull();
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });
});

describe('regional planning to quote evidence', () => {
  const districtPlanning = { ...planning, district: { district_id: 'fixture_district', crop: 'wheat' } };
  const calibration = {
    status: 'resolved', district_id: 'fixture_district', crop: 'wheat', variety_requested: null,
    tier: 'district_generic', calibration_status: 'validated', locally_calibrated: true,
    seasonal_demand_factor: 1.2, sources: ['fixture:crop-card', 'fixture:calibration'],
  };
  const districtQuote = { ...quote, inputs: { ...quote.inputs, planning: districtPlanning },
    district_calibration: calibration, source_digest_scope: 'inputs_and_district_calibration' };
  beforeEach(() => {
    mocks.cropIndex.mockReset().mockReturnValue({ data: { crops: [
      { crop_id: 'wheat', name_ar: 'قمح', name_en: 'Wheat' },
      { crop_id: 'maize', name_ar: 'ذرة صفراء', name_en: 'Maize' },
    ] } });
    mocks.post.mockReset();
    mocks.scope.mockReset().mockReturnValue(scope);
    mocks.identity.mockReset().mockReturnValue(['tenant-a', 'user-a', 'owner']);
    mocks.capabilities.mockReset().mockReturnValue({ data: { supports_fertilizer_cost_scenario: true } });
    mocks.nutrient.mockReset().mockImplementation(req => ({
      data: req ? { fertilizer_scenario: { ...quote, inputs: req.fertilizer_scenario, district_calibration: calibration } } : undefined,
    }));
  });
  function submitPlan() {
    const view = render(<FertilizerScenarioCard />);
    for (const [label, value] of [
      ['مرجع الافتراضات', planning.source_ref], ['الغلة المستهدفة (طن/هكتار)', '6'],
      ['امتصاص المغذي (كغ/طن)', '25'], ['إمداد التربة (كغ/هكتار)', '30'],
      ['تركيز المغذي في المنتج (%)', '46'], ['كفاءة الاستخدام (0.1–1)', '0.75'],
      ['معرف المديرية (اختياري)', 'fixture_district'], ['المحصول للمعايرة', 'wheat'],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    fireEvent.click(screen.getByRole('button', { name: 'احسب التقدير على الخادم' }));
    expect(mocks.nutrient).toHaveBeenLastCalledWith({ fertilizer_scenario: districtPlanning }, null);
    return view;
  }
  function plan() {
    const view = submitPlan();
    expect(screen.getByLabelText('دليل المعايرة الإقليمية')).toBeInTheDocument();
    fill();
    fireEvent.click(button());
    return view;
  }
  it('selects a bilingual crop card with a canonical ID and rejects an unrelated calibration', () => {
    mocks.nutrient.mockImplementation(req => ({
      data: req ? { fertilizer_scenario: {
        ...quote, inputs: req.fertilizer_scenario, district_calibration: { ...calibration, crop: 'maize' },
      } } : undefined,
    }));
    submitPlan();
    expect(screen.getByRole('option', { name: 'قمح / Wheat / wheat' })).toBeInTheDocument();
    expect(screen.queryByLabelText('دليل المعايرة الإقليمية')).toBeNull();
    expect(screen.queryByLabelText('تقدير الخادم')).toBeNull();
    expect(screen.queryByRole('button', { name: 'احسب تكلفة السماد على الخادم' })).toBeNull();
    expect(mocks.post).not.toHaveBeenCalled();
  });
  it.each(['isFetching', 'isPlaceholderData'])('hides the old plan and quote during %s', async flag => {
    mocks.post.mockResolvedValue({ data: { fertilizer_cost_scenario: districtQuote } });
    const view = plan();
    await waitFor(() => expect(display()).not.toBeNull());
    mocks.nutrient.mockImplementation(req => ({
      [flag]: true,
      data: req ? { fertilizer_scenario: { ...quote, inputs: req.fertilizer_scenario, district_calibration: calibration } } : undefined,
    }));
    view.rerender(<FertilizerScenarioCard />);
    expect(screen.queryByLabelText('تقدير الخادم')).toBeNull();
    expect(display()).toBeNull();
  });
  it('forwards the regional assumptions from the actual parent and displays the matching server quote', async () => {
    mocks.post.mockResolvedValue({ data: { fertilizer_cost_scenario: districtQuote } });
    plan();
    await waitFor(() => expect(display()).not.toBeNull());
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/economics/feasibility', {
      area_ha: 50, yield_t_per_ha: 6, price_per_t: 300,
      fertilizer_cost_scenario: { ...requestQuote, planning: districtPlanning },
    }, { expectedAuthScope: scope });
  });
  it.each([
    { district_calibration: { ...calibration, sources: ['fixture:crop-card', 'fixture:replacement'] } },
    { district_calibration: { ...calibration, sources: ['fixture:crop-card'] } },
    { district_calibration: { ...calibration, sources: [] } },
    { source_digest_scope: undefined },
    { product_kg: districtQuote.product_kg + 1, quoted_cost: (districtQuote.product_kg + 1) * 2 },
    { quoted_cost: districtQuote.quoted_cost + 1 },
    { estimate: { ...districtQuote.estimate, nutrient_to_apply_kg_ha: 200, product_kg_ha: 434.78 }, product_kg: 21739, quoted_cost: 43478 },
  ])('refuses quote evidence that no longer binds to the displayed plan: %o', async change => {
    mocks.post.mockResolvedValue({ data: { fertilizer_cost_scenario: { ...districtQuote, ...change } } });
    plan();
    await screen.findByRole('alert');
    expect(display()).toBeNull();
  });
});
