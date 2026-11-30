import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import FertilizerQuoteCard from './FertilizerQuoteCard';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(), capabilities: vi.fn() }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope }));
vi.mock('../../hooks/useManagerConsole', () => ({ useCostCategories: mocks.capabilities }));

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
function mount() { render(<FertilizerQuoteCard planning={planning} authScope={scope} />); }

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
