import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import SowingDepthZonesCard from './SowingDepthZonesCard';

const mocks = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn(), soil: vi.fn(), scope: vi.fn(() => 'owner') }));
vi.mock('../../services/api', () => ({ kongApi: { post: mocks.post, get: mocks.get } }));
vi.mock('../../services/api/client', () => ({ soilApi: { post: mocks.soil } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: () => 'tenant-a' }));
vi.mock('../../lib/leafletSetup', () => ({}));
vi.mock('leaflet', () => ({ default: { geoJSON: () => ({ getBounds: () => ({ isValid: () => true }) }) } }));
vi.mock('react-leaflet', () => ({ MapContainer: ({ children }: { children: React.ReactNode }) => <div data-testid="spatial-map">{children}</div>, GeoJSON: () => null }));

const zone = {
  type: 'Feature', geometry: { type: 'Polygon', coordinates: [[[44, 15], [45, 15], [45, 16], [44, 15]]] },
  properties: { zone_id: 'zone-a', zone_version: 1, kind: 'management-zone', status: 'hold', reason: 'missing_manual_assessment', unit: 'mm', advisory_only: true, operational_eligible: false, recommended_depth_mm: null, reference_range_mm: null, candidate_range_mm: null },
};
const advisory = { type: 'FeatureCollection', features: [zone], field_id: 'field-a', season_id: 'season-a', unit: 'mm', advisory_only: true, operational_eligible: false };
const openCard = () => render(<SowingDepthZonesCard fieldId="field-a" seasonId="season-a" scope="owner" />);

describe('SowingDepthZonesCard read-only boundary', () => {
  it('renders persisted polygon holds and sends only per-zone manual inputs', async () => {
    mocks.post.mockResolvedValue({ data: advisory });
    openCard();
    fireEvent.click(screen.getByText('قراءة المناطق وإعادة التقييم من دون قياسات'));
    await screen.findByTestId('spatial-map');
    expect(screen.getByText(/لا يوجد تقييم ميداني لهذه المنطقة/)).toBeTruthy();
    expect(mocks.post).toHaveBeenLastCalledWith('/api/v1/gis/cloud-native/phase6/management-zones/generate', { mode: 'sowing-depth-advisory', field_id: 'field-a', season_id: 'season-a', assessments: [] });
    fireEvent.change(screen.getAllByRole('combobox')[0], { target: { value: 'zone-a' } });
    fireEvent.change(screen.getByLabelText('بداية طبقة الرطوبة المناسبة (مم)'), { target: { value: '20' } });
    fireEvent.change(screen.getByLabelText('نهاية الطبقة (مم)'), { target: { value: '45' } });
    fireEvent.change(screen.getAllByRole('combobox')[1], { target: { value: 'clear' } });
    fireEvent.click(screen.getByText('حساب نطاق استرشادي غير محفوظ'));
    await waitFor(() => expect(mocks.post).toHaveBeenLastCalledWith(expect.any(String), { mode: 'sowing-depth-advisory', field_id: 'field-a', season_id: 'season-a', assessments: [{ zone_id: 'zone-a', zone_version: 1, moisture_from_mm: 20, moisture_to_mm: 45, seedbed_risk: 'clear' }] }));
    await screen.findByTestId('spatial-map');
  });

  it('rejects cross-field or operational payloads instead of drawing them', async () => {
    mocks.post.mockResolvedValue({ data: { ...advisory, field_id: 'field-b', operational_eligible: true } });
    openCard();
    fireEvent.click(screen.getByText('قراءة المناطق وإعادة التقييم من دون قياسات'));
    await screen.findByRole('alert');
    expect(screen.queryByTestId('spatial-map')).toBeNull();
  });

  it('shows whom the reference speaks for, the readings nobody judged, and zones of another season', async () => {
    const scoped = { ...zone, properties: { ...zone.properties, reason: 'brand_new_code', source: 'ref', source_scope: 'فيلزم رأيُ مختصّ' } };
    mocks.post.mockResolvedValue({ data: { ...advisory, features: [scoped], zones_outside_season: 2 } });
    const depth = {
      field_id: 'field-a', season_id: 'season-a', input_source: 'field_observations', operational_eligible: false, recommended_depth_mm: null, candidate_range_mm: null,
      reference_range_mm: { min: 30, max: 40 }, source: 'crop reference', source_scope: 'للذرة الرفيعة رأيُ مختصّ',
      field_context: { status: 'hold', hold_reasons: ['x'], hold_reasons_ar: ['سبب'], observations: [
        { observation_id: 'ec', property: 'ec', status: 'recorded_context', value: 25, unit: 'dS/m', decision_eligible: false },
        { observation_id: 'ec-older', property: 'ec', status: 'recorded_context', value: 4, unit: 'dS/m', decision_eligible: false },
        { observation_id: 'bulk', property: 'bulk_ec', status: 'recorded_context', value: 1, unit: 'dS/m', source_type: 'sensor', decision_eligible: false },
        { observation_id: 'old', property: 'ec', status: 'unverified_context', value: 3, unit: 'dS/m', decision_eligible: false },
      ] },
    };
    mocks.get.mockResolvedValue({ data: { sowing_depth: depth } });
    openCard();
    fireEvent.click(screen.getByText('قراءة المناطق وإعادة التقييم من دون قياسات'));
    await screen.findByText(/العدد: 2/);
    expect(screen.getByText('فيلزم رأيُ مختصّ')).toBeTruthy();
    expect(screen.getByText(/سبب غير معروف \(brand_new_code\)/)).toBeTruthy();
    fireEvent.click(screen.getByText('قراءة الأدلة الحقلية'));
    await screen.findByText('للذرة الرفيعة رأيُ مختصّ');
    expect(screen.getByText(/ملوحة العجينة المشبعة — أحدث قراءة مسجّلة، لم يُحكم عليها: 25 dS\/m/)).toBeTruthy();
    expect(screen.getByText(/التوصيل الكهربائي الظاهري — .*: 1 dS\/m/)).toBeTruthy();
    expect(screen.queryByText(/لم يُحكم عليها: [34] dS/)).toBeNull();
    mocks.get.mockResolvedValue({ data: { sowing_depth: { ...depth, field_context: { ...depth.field_context, hold_reasons_ar: [] } } } });
    fireEvent.click(screen.getByText('قراءة الأدلة الحقلية'));
    await screen.findByText(/تعذّر قراءة الأدلة الحقلية/);
  });

  // After the owner's SD-R6 patch: who stands behind a depth is told, and a depth that claims more
  // than the server may say spoils the whole answer.
  const depth = { observation_id: 'obs-depth', property: 'sowing_depth', status: 'recorded_context', value: 31, unit: 'mm',
    source_id: 'sample-1', source_type: 'field', procedure_id: 'manual-seed-placement.v1', quality_status: 'accepted',
    observed_at: '2026-01-01T10:00:00Z', decision_eligible: false,
    custody_status: 'authenticated_operator_report_unverified', physical_verification: false };
  const answer = (change: object, more: object = {}) => ({ data: { sowing_depth: {
    field_id: 'field-a', season_id: 'season-a', input_source: 'field_observations', operational_eligible: false,
    recommended_depth_mm: null, candidate_range_mm: null, reference_range_mm: { min: 20, max: 50 }, source: 'crop reference',
    field_context: { status: 'hold', hold_reasons: [], hold_reasons_ar: [], observations: [{ ...depth, ...change }] }, ...more,
  } } });
  const read = () => fireEvent.click(screen.getByText('قراءة الأدلة الحقلية'));

  it.each([
    ['authenticated_operator_report_unverified', /31 مم.*بلاغ شخص مسجّل الدخول، لم يُتحقق منه/],
    ['legacy_report_unverified', /31 مم.*سجل سابق لا يُعرف من أبلغ به/],
  ])('tells who stands behind a recorded depth: %s', async (custody_status, words) => {
    mocks.get.mockResolvedValue(answer({ custody_status }));
    openCard(); read();
    expect(await screen.findByText(words)).toBeTruthy();
  });

  it.each([
    ['no custody', { custody_status: undefined }, {}],
    ['a custody nobody knows', { custody_status: 'verified_by_machine' }, {}],
    ['a word every object carries', { custody_status: 'toString' }, {}],
    ['no word on verification', { physical_verification: undefined }, {}],
    ['a depth said to be verified', { physical_verification: true }, {}],
    ['an unverified row said to be verified', { status: 'unverified_context', physical_verification: true }, {}],
    ['a day without a time', { observed_at: '2026-01-01' }, {}],
    ['a time without a zone', { observed_at: '2026-01-01T10:00:00' }, {}],
    ['another procedure', { procedure_id: 'other' }, {}],
    ['a recorded depth without a number', { value: null }, {}],
    ['a reference range without its source', {}, { source: null }],
  ])('refuses the whole answer for %s and drops the one before', async (_, change, more) => {
    mocks.get.mockResolvedValueOnce(answer({})).mockResolvedValueOnce(answer(change, more));
    openCard(); read();
    await screen.findByText(/عمق بذر مقيس/);
    read();
    await screen.findByRole('alert');
    expect(screen.queryByText(/عمق بذر مقيس/)).toBeNull();
    expect(screen.queryByText(/النطاق المرجعي/)).toBeNull();
  });

  it('offers a recorded depth for correction and reads the field again once the new one is kept', async () => {
    mocks.get.mockResolvedValue(answer({}));
    mocks.soil.mockResolvedValue({ data: { status: 'created', observation_id: 'new', operational_eligible: false } });
    openCard(); read();
    await screen.findByText(/عمق بذر مقيس/);
    const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
    type(/^عمق البذرة/, '30'); type(/^العمق الذي حُفر/, '80'); type(/^رقم العينة/, 'again'); type(/^وقت القياس/, '2026-12-20T08:30');
    type(/^يصحّح قياسًا سابقًا/, 'obs-depth'); type(/^سبب التصحيح/, 'misread');
    mocks.get.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'تسجيل القياس' }));
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(1));
    expect(mocks.soil.mock.calls[0][1]).toMatchObject({ supersedes_observation_id: 'obs-depth' });
    await screen.findByText(/عمق بذر مقيس/);
  });

  it('takes no measured depth without a running season', () => {
    render(<SowingDepthZonesCard fieldId="field-a" seasonId={null} scope="owner" />);
    expect(screen.queryByText('تسجيل عمق بذرة قِيس في الحقل')).toBeNull();
  });

  it('reads the authenticated field-season hold and recorded depth without calling it a recommendation', async () => {
    mocks.get.mockResolvedValue({ data: { sowing_depth: {
      field_id: 'field-a', season_id: 'season-a', input_source: 'field_observations', operational_eligible: false, recommended_depth_mm: null, candidate_range_mm: null,
      reference_range_mm: { min: 20, max: 50 }, source: 'crop reference', field_context: { status: 'hold', hold_reasons: ['local_crop_variety_limits_unvalidated'], hold_reasons_ar: ['لم تُختبر حدود المحصول والصنف محلياً'], observations: [{ observation_id: 'obs-depth', property: 'sowing_depth', status: 'recorded_context', value: 31, unit: 'mm', source_id: 'sample-1', source_type: 'field', procedure_id: 'manual-seed-placement.v1', quality_status: 'accepted', observed_at: '2026-01-01T10:00:00Z', custody_status: 'legacy_report_unverified', physical_verification: false, decision_eligible: false }, { observation_id: 'obs-texture', property: 'texture', status: 'recorded_context', value: 'sandy_loam', unit: 'class', source_id: 'texture-lab', decision_eligible: false }] },
    } } });
    openCard();
    fireEvent.click(screen.getByText('قراءة الأدلة الحقلية'));
    await screen.findByText(/عمق بذر مقيس/);
    expect(screen.getByText(/عمق بذر مقيس.*31 مم/)).toBeTruthy();
    expect(screen.getByText(/ليس توصية/)).toBeTruthy();
    expect(mocks.get).toHaveBeenLastCalledWith('/api/v1/fields/field-a/seasons/season-a/state', { params: { include_sowing_depth: true } });
  });
});
