import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { STORAGE_KEYS } from '../lib/authStorage';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api/client';
import { GisWorkspace } from './GisWorkspace';

const state = vi.hoisted(() => ({ id: 'a', links: {} as Record<string, unknown> }));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => {
    const field = {
      id: state.id,
      name: 'الوادي',
      crop: 'wheat',
      area: 3,
      lat: 15,
      lon: 44,
      geometry: { type: 'Polygon', coordinates: [] },
    };
    return { field, options: [field], setFieldId: vi.fn() };
  },
}));
vi.mock('../hooks/useFieldIntegrations', () => ({
  useFieldIntegrations: () => ({
    data: { tenant_id: 't', farm_id: 'farm', field_id: state.id, links: state.links },
  }),
}));
const cache = new QueryClient();
const ui = () => (
  <QueryClientProvider client={cache}>
    <GisWorkspace />
  </QueryClientProvider>
);
const click = (text: string) => fireEvent.click(screen.getByText(text));
const fill = (name: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(name), { target: { value } });
const view = (flag: string, label: string) => {
  state.links = { [flag]: true };
  const result = render(ui());
  click(label);
  return result;
};
const api = '/api/v1/gis/cloud-native';
const response = (data: unknown) => ({ data }) as never;

beforeEach(() => {
  state.id = 'a';
  state.links = {};
  const user = { id: '42', role: 'owner', email: 'owner@example.org' };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, 't');
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'geo');
  useAuthStore.setState({
    user: user as never,
    tenantId: 't',
    token: 'geo',
    isAuthenticated: true,
    isDemoMode: false,
  });
});
afterEach(() => {
  cleanup();
  cache.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  useAuthStore.setState({ user: null, tenantId: null, token: null, isAuthenticated: false });
  sessionStorage.clear();
});

it('requires explicit farm flags and discards a late field response', async () => {
  state.links = { gis_catalog: 'true', gis_edit: false };
  const { rerender } = render(ui());
  expect(screen.queryByText('ترتيب المشاهد')).toBeNull();
  expect(screen.queryByText('حجز التحرير')).toBeNull();
  state.links = { gis_catalog: true };
  rerender(ui());
  click('مشاهد الحقل والكتالوج');
  let resolve!: (v: never) => void;
  const get = vi.spyOn(kongApi, 'get').mockReturnValue(
    new Promise<never>((r) => {
      resolve = r;
    }),
  );
  click('معالم الحقل');
  const options = get.mock.calls[0][1]!;
  expect(options.params).toEqual({ field_id: 'a', workspace_field: 'a' });
  expect(options.expectedAuthScope).toBe('["t","42"]');
  state.id = 'b';
  rerender(ui());
  expect(options.signal?.aborted).toBe(true);
  await act(async () => resolve(response({ features: [{ id: 'a', properties: { name: 'private' } }] })));
  expect(screen.queryByText(/private/)).toBeNull();
});

it('loads only a ranked field raster, with authenticated blobs and cleanup', async () => {
  const create = vi.fn(() => 'blob:tile'),
    revoke = vi.fn();
  vi.stubGlobal(
    'URL',
    Object.assign(class extends URL {}, { createObjectURL: create, revokeObjectURL: revoke }),
  );
  const get = vi
    .spyOn(kongApi, 'get')
    .mockResolvedValueOnce(
      response({
        ranked: [
          {
            score: 80,
            scene_id: 's',
            accepted: true,
            record: {
              id: 'r1',
              field_id: 'a',
              tenant_id: 't',
              index_type: 'ndvi',
              product_date: '2026-04-02',
            },
          },
        ],
      }),
    )
    .mockResolvedValueOnce(response({ bounds: [44, 15, 44.1, 15.1], minzoom: 8, maxzoom: 18 }))
    .mockResolvedValueOnce(response(new Blob(['tile'], { type: 'image/png' })));
  const { unmount } = view('gis_catalog', 'مشاهد الحقل والكتالوج');
  click('ترتيب المشاهد');
  fireEvent.click(await screen.findByText('معاينة البلاطة'));
  expect(await screen.findByAltText('بلاطة مركز المشهد المحدد')).toHaveAttribute('src', 'blob:tile');
  expect(get.mock.calls[2][0]).toMatch(/rasters\/r1\/tiles\/14\/\d+\/\d+\.png$/);
  expect(get.mock.calls[2][1]?.responseType).toBe('blob');
  unmount();
  expect(revoke).toHaveBeenCalledWith('blob:tile');
});

it('locks, persists a note and releases only this field', async () => {
  const post = vi
    .spyOn(kongApi, 'post')
    .mockResolvedValueOnce(
      response({ locked: true, expires_at: new Date(Date.now() + 900000).toISOString(), field_id: 'a' }),
    )
    .mockResolvedValueOnce(response({ field_id: 'a', undo_stack: [{ note: 'حد شمالي' }], redo_stack: [] }));
  const del = vi.spyOn(kongApi, 'delete').mockResolvedValue(response({ released: true }));
  view('gis_edit', 'جلسة تحرير الخريطة');
  expect(screen.queryByText('حفظ الجلسة')).toBeNull();
  click('حجز التحرير');
  await screen.findByText('حفظ الجلسة');
  fill('ملاحظة على الخريطة', 'حد شمالي');
  click('حفظ الملاحظة');
  expect(await screen.findByText('حد شمالي')).toBeInTheDocument();
  expect(post.mock.calls[1][1]).toEqual({ field_id: 'a', action: 'push', event: { note: 'حد شمالي' } });
  expect(screen.getByText('إعادة')).toBeDisabled();
  click('تحرير حجزي');
  await screen.findByText('تم تحرير الحجز.');
  expect(del.mock.calls[0][0]).toBe(api + '/locks/a');
  expect(screen.queryByText('حد شمالي')).toBeNull();
});

it('preserves Arabic zero, rejects empty costs, and accepts a multi-zone profit', async () => {
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue(
    response({
      features: [
        { zone: 1, profit_per_ha: -30 },
        { zone: 2, profit_per_ha: 70 },
      ],
    }),
  );
  view('gis_analysis', 'الحدود والتحليل الزراعي');
  fill(/إنتاج كل منطقة/, '٠، ٢٫٥');
  fill('سعر الطن', '٤٠');
  click('حساب الربحية');
  await screen.findByRole('alert');
  expect(post).not.toHaveBeenCalled();
  fill(/تكلفة الهكتار/, '٣٠');
  click('حساب الربحية');
  await screen.findByText(/صافي الربح.*-30.*70/);
  expect(post.mock.calls[0][1]).toEqual({
    zones: [
      { zone: 1, expected_yield_t_ha: 0 },
      { zone: 2, expected_yield_t_ha: 2.5 },
    ],
    market_price_per_t: 40,
    variable_costs_per_ha: { total: 30 },
  });
});

it('blocks signed URLs and keeps cloud unknown until a scoped raster receipt', async () => {
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue(
    response({
      registered: true,
      quality: { score: 60 },
      stac_item: { id: 's1', properties: { 'sahool:tenant_id': 't', 'sahool:field_id': 'a' } },
    }),
  );
  view('gis_cog', 'تسجيل صورة COG');
  fill('عنوان الصورة', 'https://cdn.example/x.tif?key=secret');
  fill('تاريخ المنتج', '2026-04-01');
  fill('رمز المؤشر', 'NDVI');
  click('تسجيل الصورة للحقل');
  await screen.findByRole('alert');
  expect(post).not.toHaveBeenCalled();
  fill('عنوان الصورة', 'https://cdn.example/x.tif');
  click('تسجيل الصورة للحقل');
  await screen.findByText(/سُجّل المشهد s1/);
  expect(post.mock.calls[0][1]).toMatchObject({
    index_type: 'ndvi',
    cloud_pct: null,
    resolution_m: null,
    field_id: 'a',
  });
});

it('reports a registration conflict passed through the raster proxy without suggesting a lock', async () => {
  vi.spyOn(kongApi, 'post').mockRejectedValue({
    response: { status: 409, data: { detail: { detail: 'cog_registration_conflict' } } },
  });
  view('gis_cog', 'تسجيل صورة COG');
  fill('عنوان الصورة', 'https://cdn.example/x.tif');
  fill('تاريخ المنتج', '2026-04-01');
  fill('رمز المؤشر', 'NDVI');
  click('تسجيل الصورة للحقل');
  expect((await screen.findByRole('alert')).textContent).toContain('حُفظ السجل السابق دون تعديل');
});

it('downloads JSONL under its actual extension, never as Parquet', async () => {
  state.links = { gis_export: true };
  const create = vi.fn(() => 'blob:download');
  vi.stubGlobal(
    'URL',
    Object.assign(class extends URL {}, { createObjectURL: create, revokeObjectURL: vi.fn() }),
  );
  let filename = '';
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    filename = this.download;
  });
  const post = vi
    .spyOn(kongApi, 'post')
    .mockResolvedValue(response(new Blob(['{}'], { type: 'application/x-ndjson' })));
  render(ui());
  click('تنزيل هندسة الحقل');
  await screen.findByText(/تم تجهيز JSONL/);
  expect(filename).toBe('field-a.jsonl');
  expect(post.mock.calls[0][2]?.params).toEqual({ workspace_field: 'a', field_id: 'a', download: true });
});

it('uses server index choices, allows custom products and clears the previous result', async () => {
  const get = vi
    .spyOn(kongApi, 'get')
    .mockResolvedValueOnce(response({ conformsTo: [] }))
    .mockResolvedValueOnce(response({ properties: { index_type: { enum: ['all', 'ndmi', 'farm_index'] } } }))
    .mockResolvedValueOnce(response({ title: 'OGC', links: [] }))
    .mockResolvedValueOnce(response({ ranked: [] }));
  view('gis_catalog', 'مشاهد الحقل والكتالوج');
  click('معايير STAC وخدمات OGC');
  await screen.findByText(/مرشحات البحث/);
  expect(document.querySelector('datalist option[value="farm_index"]')).toBeTruthy();
  fill('المؤشر', 'custom_1');
  expect(screen.queryByText(/مرشحات البحث/)).toBeNull();
  click('ترتيب المشاهد');
  await screen.findByText(/لا توجد مشاهد لهذا المؤشر/);
  expect(get.mock.calls[3][1]?.params).toMatchObject({ index_type: 'custom_1' });
  fill('المؤشر', '../x');
  click('ترتيب المشاهد');
  await screen.findByRole('alert');
  expect(get).toHaveBeenCalledTimes(4);
});
