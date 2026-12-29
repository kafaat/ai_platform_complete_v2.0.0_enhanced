// Boxes that are plain text (inputMode, not type="number") reach the page with whatever was typed.
// What is not a number was replaced by a default, by zero or by "from the field", without a word.
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ComponentType } from 'react';

const sent = vi.hoisted(() => ({ body: vi.fn() }));
const pending = () => new Promise(() => undefined);
vi.mock('../services/api', async original => ({
  ...(await original<typeof import('../services/api')>()),
  simulateFieldWaterTwin: (_field: string, body: unknown) => { sent.body(body); return pending(); },
  computeFieldEtcDual: (_field: string, body: unknown) => { sent.body(body); return pending(); },
}));
vi.mock('../services/api/irrigationEngineeringCalculator', async original => ({
  ...(await original<typeof import('../services/api/irrigationEngineeringCalculator')>()),
  calculateIrrigationEngineering: (body: unknown) => { sent.body(body); return pending(); },
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({ options: [{ id: 'f1', name: 'f1' }], isLoading: false, fieldId: 'f1', setFieldId: vi.fn() }),
}));
vi.mock('../hooks/useAuth', async original => {
  const real = await original<typeof import('../hooks/useAuth')>();
  const state = { user: { tenant_id: 't1', role: 'owner' } };
  return { ...real, useAuthStore: (pick?: (s: unknown) => unknown) => (pick ? pick(state) : state) };
});
vi.mock('../hooks/useApi', async original => ({
  ...(await original<typeof import('../hooks/useApi')>()),
  useDocuments: () => ({ data: [], isLoading: false, isError: false, refetch: vi.fn() }),
  useCreateDocument: () => ({ isPending: false, mutateAsync: async (body: unknown) => { sent.body(body); } }),
  useStartFieldIntelligenceJob: () => ({ isPending: false, mutate: (body: unknown) => sent.body(body) }),
  useFieldIntelligenceJob: () => ({ data: undefined }),
  useCancelFieldIntelligenceJob: () => ({ isPending: false, mutate: vi.fn() }),
}));

import WaterTwinPage from './WaterTwinPage';
import EtcDualPage from './EtcDualPage';
import IrrigationEngineeringPage from './IrrigationEngineeringPage';
import DocumentsPage from './DocumentsPage';
import FieldIntelligencePage from './FieldIntelligencePage';

const open = (Page: ComponentType) => { render(<MemoryRouter><Page /></MemoryRouter>); };
const type = (label: RegExp, text: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value: text } });
const press = (name: RegExp) => fireEvent.click(screen.getAllByRole('button', { name }).slice(-1)[0]);

beforeEach(() => { sent.body.mockReset(); });
afterEach(cleanup);

describe('water twin uses the existing root-zone engine only on explicit scenario selection', () => {
  const enable = () => fireEvent.click(screen.getByLabelText(/اشتقاق TAW\/RAW/));
  it('sends the selected texture instead of overriding root-zone capacity', () => {
    open(WaterTwinPage);
    enable();
    type(/قوام التربة/, 'sandy loam');
    press(/حاكِ السيناريو/);
    const body = sent.body.mock.calls[0][0];
    expect(body.texture).toBe('sandy loam');
    expect(body).not.toHaveProperty('taw_mm');
    expect(body).not.toHaveProperty('raw_mm');
    expect(body.initial_depletion_mm).toBeNull();
    expect(body.daily_etc_mm).toBeNull();
  });
  it('does not silently invent a soil texture', () => {
    open(WaterTwinPage);
    enable();
    press(/حاكِ السيناريو/);
    expect(sent.body).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toContain('قوام التربة');
  });
  it('restores explicit scenario capacities and drops the derived-mode texture', () => {
    open(WaterTwinPage);
    enable();
    type(/قوام التربة/, 'clay');
    enable();
    press(/حاكِ السيناريو/);
    const body = sent.body.mock.calls[0][0];
    expect(body.taw_mm).toBe(100);
    expect(body.raw_mm).toBe(40);
    expect(body).not.toHaveProperty('texture');
  });
  it('keeps an explicit zero depletion distinct from a missing seed', () => {
    open(WaterTwinPage);
    enable();
    type(/قوام التربة/, 'loam');
    type(/نضوب ابتدائيّ/, '٠');
    press(/حاكِ السيناريو/);
    expect(sent.body.mock.calls[0][0].initial_depletion_mm).toBe(0);
  });
});

describe('the water twin starts from the ledger unless a person says otherwise', () => {
  it.each([['left empty', undefined, null], ['typed', '35', 35], ['typed as zero', '0', 0]])(
    'initial depletion %s', (_name, text, expected) => {
      open(WaterTwinPage);
      if (text !== undefined) type(/نضوب ابتدائيّ/, text);
      press(/حاكِ السيناريو/);
      expect(sent.body.mock.calls).toHaveLength(1);
      expect(sent.body.mock.calls[0][0].initial_depletion_mm).toBe(expected);
    });
});

type Case = { page: ComponentType; before?: () => void; label: RegExp; field: string; button: RegExp; whole?: boolean; empty?: number | null };
const engineering = () => {
  type(/معرّف الحقل/, 'f1'); type(/معرّف النظام/, 's1'); type(/اسم/, 'n');
  type(/المساحة المرويّة/, '10'); type(/العمق الصافي/, '20');
};
const pivot = () => {
  engineering();
  fireEvent.change(screen.getByLabelText(/نوع النظام/), { target: { value: 'center_pivot' } });
};
const document_ = () => {
  fireEvent.click(screen.getAllByRole('button', { name: /تسجيل وثيقة/ })[0]);
  type(/العنوان|عنوان/, 'عقد');
};
const cases: [string, Case][] = [
  ['twin TAW', { page: WaterTwinPage, label: /^TAW/, field: 'taw_mm', button: /حاكِ/ }],
  ['twin RAW', { page: WaterTwinPage, label: /^RAW/, field: 'raw_mm', button: /حاكِ/ }],
  ['twin horizon', { page: WaterTwinPage, label: /^الأفق/, field: 'horizon_days', button: /حاكِ/, whole: true }],
  ['twin irrigation', { page: WaterTwinPage, label: /^ريّ يوميّ/, field: 'baseline_irrigation_mm', button: /حاكِ/ }],
  ['twin rain', { page: WaterTwinPage, label: /^مطر يوميّ/, field: 'daily_rain_mm', button: /حاكِ/ }],
  ['twin ETc', { page: WaterTwinPage, label: /^ETc يوميّ/, field: 'daily_etc_mm', button: /حاكِ/, empty: null }],
  ['twin depletion', { page: WaterTwinPage, label: /^نضوب/, field: 'initial_depletion_mm', button: /حاكِ/, empty: null }],
  ['etc max', { page: EtcDualPage, label: /عظمى/, field: 'temp_max_c', button: /^احسب/ }],
  ['etc min', { page: EtcDualPage, label: /صغرى/, field: 'temp_min_c', button: /^احسب/ }],
  ['etc humidity', { page: EtcDualPage, label: /رطوبة/, field: 'humidity_pct', button: /^احسب/ }],
  ['etc wind', { page: EtcDualPage, label: /رياح/, field: 'wind_speed_m_s', button: /^احسب/ }],
  ['etc solar', { page: EtcDualPage, label: /إشعاع/, field: 'solar_radiation_mj_m2', button: /^احسب/ }],
  ['etc latitude', { page: EtcDualPage, label: /خط العرض/, field: 'latitude_deg', button: /^احسب/ }],
  ['etc elevation', { page: EtcDualPage, label: /الارتفاع/, field: 'elevation_m', button: /^احسب/ }],
  ['etc day', { page: EtcDualPage, label: /يوم السنة/, field: 'day_of_year', button: /^احسب/, whole: true }],
  ['etc NDVI', { page: EtcDualPage, label: /NDVI/, field: 'ndvi', button: /^احسب/, empty: null }],
  ['etc age', { page: EtcDualPage, label: /العمر/, field: 'days_after_planting', button: /^احسب/, whole: true, empty: null }],
  ['engineering rain', { page: IrrigationEngineeringPage, before: engineering, label: /المطر الفعّال/, field: 'effectiveRainMm', button: /احسب|حساب/, empty: 0 }],
  ['engineering area', { page: IrrigationEngineeringPage, before: engineering, label: /المساحة المرويّة/, field: 'irrigatedAreaHa', button: /احسب|حساب/ }],
  ['engineering depth', { page: IrrigationEngineeringPage, before: engineering, label: /العمق الصافي/, field: 'netDepthMm', button: /احسب|حساب/ }],
  ['pivot length', { page: IrrigationEngineeringPage, before: pivot, label: /طول الذراع/, field: 'lengthM', button: /احسب|حساب/ }],
  ['document size', { page: DocumentsPage, before: document_, label: /الحجم/, field: 'size_bytes', button: /حفظ|تسجيل/, whole: true, empty: undefined }],
  ['analysis latitude', { page: FieldIntelligencePage, label: /^lat/, field: 'lat', button: /حلّل|تحليل|شغّل|ابدأ/, empty: undefined }],
  ['analysis longitude', { page: FieldIntelligencePage, label: /^lon/, field: 'lon', button: /حلّل|تحليل|شغّل|ابدأ/, empty: undefined }],
];

describe.each(cases)('%s', (_name, { page, before, label, field, button, whole, ...rest }) => {
  it('reads digits as an Arabic keyboard types them', () => {
    open(page); before?.();
    type(label, whole ? '١٢' : '١٫٥');
    press(button);
    expect(sent.body.mock.calls).toHaveLength(1);
    expect(sent.body.mock.calls[0][0][field]).toBe(whole ? 12 : 1.5);
  });

  it('says which box holds no number, and sends nothing', () => {
    open(page); before?.();
    type(label, '12x');
    press(button);
    expect(sent.body).not.toHaveBeenCalled();
    const told = within(screen.getByRole('alert')).getByText(/«12x» ليس رقمًا مقروءًا/);
    expect(told.textContent).toMatch(label);
    type(label, '12');
    press(button);
    expect(sent.body.mock.calls[0][0][field]).toBe(12);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  // Nobody typed a number: an optional box says so, and a needed one is asked for.
  it('is never filled when it is emptied', () => {
    open(page); before?.();
    type(label, '7');
    type(label, ' ');
    press(button);
    if ('empty' in rest) {
      expect(sent.body.mock.calls).toHaveLength(1);
      expect(sent.body.mock.calls[0][0][field]).toBe(rest.empty);
      return;
    }
    expect(sent.body).not.toHaveBeenCalled();
    if (page === IrrigationEngineeringPage) return; // its button waits for these boxes
    expect(within(screen.getByRole('alert')).getByText(/اكتب رقمًا/).textContent?.trim()).toMatch(label);
  });
});

it.each([['area', /المساحة المرويّة/], ['depth', /العمق الصافي/], ['pivot length', /طول الذراع/]])(
  'asks for more than zero: %s', (_name, label) => {
    open(IrrigationEngineeringPage); pivot();
    type(/طول الذراع/, '300');
    type(label, '٠');
    press(/احسب|حساب/);
    expect(sent.body).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toContain('أكبر من صفر');
  });

it.each(['300', '٠', '12x'])('leaves out an arm length of another kind of system: %s', text => {
  open(IrrigationEngineeringPage); pivot();
  type(/طول الذراع/, text);
  fireEvent.change(screen.getByLabelText(/نوع النظام/), { target: { value: 'drip' } });
  press(/احسب|حساب/);
  expect(sent.body.mock.calls[0][0].lengthM).toBeNull();
});

it('keeps the simulated days within what the server accepts', () => {
  open(WaterTwinPage);
  type(/^الأفق/, '٩٠');
  press(/حاكِ/);
  expect(sent.body.mock.calls[0][0].horizon_days).toBe(60);
});
