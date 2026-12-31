import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import type { FieldData } from '../components/AddFieldWithMap';
import { useAuthStore } from '../hooks/useAuth';
import type { FieldImportInput } from '../services/api';
import { kongApi } from '../services/api';
import SetupCabin from './SetupCabin';

// Leave the route, wizard, season form, and HTTP adapter in place. A browser supplies
// the drawn or imported geometry to this seam; no Leaflet rendering is needed here.
const drawing = vi.hoisted(() => ({ save: null as ((data: FieldData) => Promise<void>) | null }));

vi.mock('../components/AddFieldWithMap', () => ({
  default: ({ onImport, onSave }: {
    onImport: (data: FieldImportInput) => Promise<void>;
    onSave: (data: FieldData) => Promise<void>;
  }) => {
    drawing.save = onSave;
    return (
      <button type="button" onClick={() => void onImport({
        name: 'الحقل المستورد',
        format: 'geojson',
        content: '{"type":"Polygon","coordinates":[]}',
        idempotency_key: 'stable-import-key',
      })}>استيراد حدود الحقل</button>
    );
  },
}));

function visit(role = 'owner') {
  useAuthStore.setState({
    user: { role, email: 'setup@example.test', tenant_id: 'test-setup' },
    tenantId: 'test-setup',
    isAuthenticated: true,
  });
  vi.spyOn(kongApi, 'get').mockResolvedValue({ data: [] });
  const post = vi.spyOn(kongApi, 'post');
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><SetupCabin /></MemoryRouter>
    </QueryClientProvider>,
  );
  return post;
}

function edit(label: string, value: string) {
  // The form's existing labels are siblings of their controls.
  const input = screen.getByText(label).parentElement?.querySelector('input, select, textarea');
  expect(input).toBeInTheDocument();
  fireEvent.change(input!, { target: { value } });
}

afterEach(() => {
  cleanup();
  drawing.save = null;
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

it('imports with a retry header, forwards season values, and keeps the form open after a failed save', async () => {
  const post = visit();
  post.mockResolvedValueOnce({ data: { field_id: 'imported-id', crop: 'خضروات' } })
    .mockRejectedValueOnce({ response: { status: 422, data: { detail: 'راجع بيانات الموسم' } } })
    .mockResolvedValueOnce({ data: { season_id: 'saved-season' } });

  fireEvent.click(screen.getByRole('button', { name: 'إنشاء حقل جديد' }));
  fireEvent.click(screen.getByRole('button', { name: 'استيراد حدود الحقل' }));
  expect(await screen.findByText(/غير محدَّد — اختر المحصول/)).toBeInTheDocument();
  expect(post).toHaveBeenNthCalledWith(1, '/api/v1/fields/import', {
    name: 'الحقل المستورد', format: 'geojson', content: '{"type":"Polygon","coordinates":[]}',
  }, { headers: { 'Idempotency-Key': 'stable-import-key' } });

  const addCrop = screen.getByRole('button', { name: 'إضافة محصول' });
  fireEvent.click(addCrop);
  fireEvent.click(screen.getByRole('button', { name: /طماطم/ }));
  fireEvent.click(screen.getByRole('button', { name: 'إزالة طماطم' }));
  expect(screen.queryByRole('button', { name: 'إزالة طماطم' })).toBeNull();
  fireEvent.click(addCrop);
  fireEvent.click(screen.getByRole('button', { name: /قمح/ }));

  edit('تسوية الأرض', '2026-10-01');
  edit('حراثة الأرض', '2026-10-05');
  edit('تاريخ البذار', '2026-10-10');
  edit('إنتاجيّة مستهدفة (كجم/هـ)', '0');
  edit('كثافة النبات (نبات/م²)', '0');
  edit('مصدر البذور / الصنف', 'معتمد');
  edit('كمية البذور (كجم/هـ)', '120');
  edit('نوع الحراثة', 'conventional');
  edit('مرحلة النضج', 'medium');
  fireEvent.click(screen.getByRole('button', { name: /حقول اختياريّة/ }));
  edit('ملاحظات', 'موسم أول');

  const save = screen.getByRole('button', { name: 'حفظ الموسم' });
  fireEvent.click(save);
  expect(await screen.findByText('راجع بيانات الموسم')).toBeInTheDocument();
  expect(screen.queryByText('فحوص التربة المخبريّة')).toBeNull();

  const [url, body] = post.mock.calls[1];
  expect(url).toBe('/api/v1/fields/imported-id/seasons');
  expect(JSON.parse(JSON.stringify(body))).toEqual({
    crops: ['قمح'],
    irrigation_type: 'drip',
    land_leveling_date: '2026-10-01',
    plowing_date: '2026-10-05',
    sowing_date: '2026-10-10',
    target_yield_kg_ha: 0,
    plant_density: 0,
    seed_variety_source: 'معتمد',
    seed_rate_kg_ha: 120,
    tillage_type: 'conventional',
    maturity: 'medium',
    notes_ar: 'موسم أول',
  });

  fireEvent.click(save);
  expect(await screen.findByText('فحوص التربة المخبريّة')).toBeInTheDocument();
  expect(post).toHaveBeenCalledTimes(3);
  expect(post.mock.calls[2]).toEqual(post.mock.calls[1]);
});

it('propagates a field creation failure and advances with the same idempotency key on retry', async () => {
  const post = visit();
  post.mockRejectedValueOnce(new Error('field POST unavailable'))
    .mockResolvedValueOnce({ data: { field_id: 'created-id', name: 'حقل جديد' } });
  fireEvent.click(screen.getByRole('button', { name: 'إنشاء حقل جديد' }));
  const payload: FieldData = {
    name: 'حقل جديد', manager: 'مالك الحقل', crop: 'قمح صلب', soil_type: 'loam',
    area_ha: 3, geometry: { type: 'Polygon', coordinates: [[[44, 15], [44.1, 15], [44.1, 15.1], [44, 15]]] },
    boundary_metadata: { source: 'manual', mode: 'manual' },
    map_view: { lat: 15, lng: 44, zoom: 12 },
    idempotency_key: 'stable-create-key',
  };

  await act(async () => { await expect(drawing.save!(payload)).rejects.toThrow('field POST unavailable'); });
  expect(screen.getByRole('button', { name: 'استيراد حدود الحقل' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'حفظ الموسم' })).toBeNull();

  await act(async () => { await drawing.save!(payload); });
  expect(await screen.findByRole('button', { name: 'حفظ الموسم' })).toBeInTheDocument();
  expect(post).toHaveBeenCalledTimes(2);
  expect(post.mock.calls[0]).toEqual(post.mock.calls[1]);
  expect(post.mock.calls[1]?.[0]).toBe('/api/v1/fields');
  expect(post.mock.calls[1]?.[1]).toMatchObject({
    soil_type: payload.soil_type, geometry: payload.geometry, boundary_metadata: payload.boundary_metadata,
  });
  expect(post.mock.calls[1]?.[1]).not.toHaveProperty('map_view');
  expect(post.mock.calls[1]?.[1]).not.toHaveProperty('idempotency_key');
  expect(post.mock.calls[1]?.[2]).toEqual({ headers: { 'Idempotency-Key': 'stable-create-key' } });
});

it('keeps the field setup action out of the viewer screen', async () => {
  const post = visit('viewer');
  expect(await screen.findByText('لا مزارع مُسجّلة.')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'إنشاء حقل جديد' })).toBeNull();
  expect(post).not.toHaveBeenCalled();
});
