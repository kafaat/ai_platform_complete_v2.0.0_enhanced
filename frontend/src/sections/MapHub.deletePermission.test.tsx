import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { FIELDS } from '../../e2e/fixtures/fields';
import ToastContainer from '../components/ToastContainer';
import { getAuthScope, STORAGE_KEYS } from '../lib/authStorage';
import { useAuthStore } from '../hooks/useAuth';
import {
  indicatorsApi, kongApi, rasterApi, soilApi, vegetationApi, weatherApi, type FieldDetail,
} from '../services/api';
import { toastStore } from '../services/websocket';
import MapHub from './MapHub';

// Tile rendering requires a browser. Keep the MapHub controls, selection and toasts real.
vi.mock('../components/maphub/HubMap', () => ({ default: () => null }));
vi.mock('../components/AddFieldWithMap', () => ({ default: () => <div data-testid="field-editor" /> }));

const tenantId = 'maphub-delete-test';
const field = FIELDS[0];
const deletePath = `/api/v1/fields/${field.field_id}`;
const detail: FieldDetail = {
  ...field, farm_id: 'farm-1', quality_grade: '', health_summary_ar: '',
};

function setRole(role: string, tenant = tenantId, email = 'map-user@example.test', token = 'first-session') {
  const user = { role, tenant_id: tenant, email };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
  useAuthStore.setState({
    user, tenantId: tenant, token,
    isAuthenticated: true,
  });
}

async function visit(role: string, initialDetail = detail, client = new QueryClient({ defaultOptions: { queries: { retry: false } } }), add = false) {
  setRole(role);
  // MapHub uses the unpaged geometry response for the map. MyFields uses the separate
  // paged response, covered by MyFieldsPage.paging.test.tsx.
  let fields = FIELDS;
  vi.spyOn(kongApi, 'get').mockImplementation(async path => {
    if (path === '/api/v1/fields') return { data: fields };
    if (path === deletePath) return { data: initialDetail };
    return { data: {} };
  });
  vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  for (const client of [indicatorsApi, rasterApi, soilApi, vegetationApi, weatherApi]) {
    vi.spyOn(client, 'get').mockResolvedValue({ data: {} });
  }
  const remove = vi.spyOn(kongApi, 'delete').mockImplementation(async () => {
    fields = fields.filter(item => item.field_id !== field.field_id);
    return { data: { field_id: field.field_id, deleted: true } };
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/map-center?field_id=${field.field_id}${add ? '&add=1' : ''}`]}>
        <MapHub />
        <ToastContainer />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByTestId('selected-field-name')).toHaveTextContent(field.name_ar);
  return remove;
}

function openConfirmation() {
  fireEvent.click(screen.getByTestId('delete-selected-field'));
  return within(screen.getByRole('dialog')).getByRole('button', { name: 'حذف نهائي' });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  for (const toast of toastStore.getAll()) toastStore.remove(toast.id);
  localStorage.clear();
  sessionStorage.clear();
});

it.each([
  ['owner', true], ['manager', true], ['agronomist', false],
  ['worker', false], ['viewer', false], ['platform_admin', false],
] as const)('uses FIELD_CREATE for the %s map palette, tools, merge and deep link', async (role, allowed) => {
  await visit(role, undefined, undefined, true);
  const palette = within(screen.getByTestId('maphub-action-from-map-palette'));
  const add = palette.getByRole('button', { name: 'حقل جديد' });
  expect(add).toHaveProperty('disabled', !allowed);
  expect(Boolean(screen.queryByText('دمج/تقسيم'))).toBe(allowed);
  expect(Boolean(screen.queryByTestId('btn-circle-field'))).toBe(allowed);
  expect(Boolean(screen.queryByTestId('btn-freehand-field'))).toBe(allowed);
  expect(Boolean(screen.queryByTestId('field-editor'))).toBe(allowed);
});

it('lets the owner confirm deletion and refreshes the field list', async () => {
  const remove = await visit('owner');
  const confirm = openConfirmation();

  await act(async () => { fireEvent.click(confirm); });

  expect(remove).toHaveBeenCalledExactlyOnceWith(deletePath, expect.objectContaining({ expectedAuthScope: getAuthScope() }));
  expect(await screen.findByText('🗑️ تم حذف الحقل')).toBeInTheDocument();
  await waitFor(() => expect(screen.getByTestId('selected-field-name')).toHaveTextContent(FIELDS[1].name_ar));
  expect(screen.queryByRole('option', { name: field.name_ar })).not.toBeInTheDocument();
});

it('cancels the confirmation when a field refresh selects a replacement', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const remove = await visit('owner', detail, client);
  openConfirmation();

  act(() => { client.setQueryData(['fields', tenantId], { fields: FIELDS.slice(1) }); });
  await waitFor(() => expect(screen.getByTestId('selected-field-name')).toHaveTextContent(FIELDS[1].name_ar));
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(remove).not.toHaveBeenCalled();
});

it.each([
  ['tenant', 'another-tenant', 'map-user@example.test', 'first-session'],
  ['account', tenantId, 'another@example.test', 'first-session'],
  ['session', tenantId, 'map-user@example.test', 'new-session'],
])('rejects a pending click and cancels confirmation after a %s change', async (_change, tenant, email, token) => {
  const remove = await visit('owner');
  const confirm = openConfirmation();
  await act(async () => {
    setRole('owner', tenant, email, token);
    confirm.click();
  });

  expect(remove).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  await act(async () => { setRole('owner'); });
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

it('cancels a queued DELETE when the same account starts a new session before transport', async () => {
  const remove = await visit('owner');
  const confirm = openConfirmation();
  let complete!: () => void;
  remove.mockImplementationOnce(() => new Promise(resolve => {
    complete = () => resolve({ data: { deleted: true } });
  }));
  await act(async () => {
    confirm.click();
    setRole('owner', tenantId, 'map-user@example.test', 'next-session');
    complete();
  });
  const [, config] = remove.mock.calls[0];
  expect(config?.signal?.aborted).toBe(true);
  expect(screen.queryByText('🗑️ تم حذف الحقل')).not.toBeInTheDocument();
});

it.each(['viewer', 'worker', 'agronomist', 'manager'])('hides field deletion for %s', async role => {
  const remove = await visit(role);

  expect(screen.queryByTestId('delete-selected-field')).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(remove).not.toHaveBeenCalled();
});

it.each(['viewer', 'worker', 'agronomist', 'manager'])('rejects a pending confirmation after the owner becomes %s', async role => {
  const remove = await visit('owner');
  const confirm = openConfirmation();

  // The refreshed role is already current when a click reaches the old confirmation,
  // even if React has not committed the matching controls yet.
  await act(async () => {
    setRole(role);
    expect(confirm).toBeInTheDocument();
    confirm.click();
  });

  expect(remove).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.getByTestId('selected-field-name')).toHaveTextContent(field.name_ar);

  act(() => { setRole('owner'); });
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

it.each([
  ['ledger history', 'لا يمكن حذف الحقل: لمواسم الحقل سجلّات في دفتر العمليات والتكلفة (farm_operation_ledger) — سجلّ الكلفة لا يُمحى. يبقى الحقل ما دامت سجلّاته قائمة.'],
  ['an active season', 'للحقل موسم نشط — أغلِقه قبل الحذف (تفادي محو بيانات قيد الاستخدام).'],
])('displays the 409 reason for %s and keeps the selected field', async (_reason, message) => {
  const remove = await visit('owner');
  remove.mockRejectedValueOnce({ message: 'Request failed with status code 409', response: { status: 409, data: { detail: message } } });
  const confirm = openConfirmation();

  await act(async () => { fireEvent.click(confirm); });

  expect(await screen.findByText(message)).toBeInTheDocument();
  expect(remove).toHaveBeenCalledExactlyOnceWith(deletePath, expect.objectContaining({ expectedAuthScope: getAuthScope() }));
  expect(screen.queryByText('🗑️ تم حذف الحقل')).not.toBeInTheDocument();
  expect(screen.getByTestId('selected-field-name')).toHaveTextContent(field.name_ar);
  expect(screen.getByRole('option', { name: field.name_ar, selected: true })).toBeInTheDocument();
});

it('reads the latest season and saves only edited field attributes after a failed PATCH', async () => {
  await visit('owner', { ...detail, area_ha: 12, crop: 'خضروات', soil_ph: 7 });
  const get = vi.mocked(kongApi.get);
  const recent = [{ status: 'planned', crops: ['شعير'], target_yield_kg_ha: 0, actual_yield_kg_ha: null }];
  const defaultGet = get.getMockImplementation()!;
  let saved = false;
  get.mockImplementation((path, ...args) => {
    if (path === `${deletePath}/seasons`) return Promise.resolve({ data: recent });
    if (path === deletePath && saved) return Promise.resolve({ data: { ...detail, soil_ph: 6.5 } });
    return defaultGet(path, ...args);
  });
  const patch = vi.spyOn(kongApi, 'patch')
    .mockRejectedValueOnce({ response: { status: 503, data: { detail: 'خدمة الحقول غير متاحة' } } })
    .mockImplementationOnce(async () => { saved = true; return { data: { ...detail, soil_ph: 6.5 } }; });

  fireEvent.click(screen.getByRole('button', { name: 'تفاصيل الحقل ومواسمه' }));
  const drawer = within(await screen.findByRole('dialog', { name: `تفاصيل ${field.name_ar}` }));
  expect(await drawer.findByText('شعير')).toBeInTheDocument();
  expect(drawer.getByText('0 كجم/هـ')).toBeInTheDocument();
  expect(get).toHaveBeenCalledWith(
    `${deletePath}/seasons`,
    expect.objectContaining({ expectedAuthScope: expect.any(String) }),
  );
  expect(drawer.queryByText(/المساحة/)).toBeNull();
  const acidity = drawer.getByPlaceholderText('0–14');
  expect(acidity).toHaveValue(7);
  fireEvent.change(acidity, { target: { value: '6.5' } });
  fireEvent.click(drawer.getByRole('button', { name: 'حفظ التفاصيل' }));
  expect(await screen.findByText('خدمة الحقول غير متاحة')).toBeInTheDocument();
  expect(acidity).toHaveValue(6.5);

  fireEvent.click(drawer.getByRole('button', { name: 'حفظ التفاصيل' }));
  expect(await screen.findByText('✅ تم حفظ التفاصيل')).toBeInTheDocument();
  expect(patch.mock.calls).toEqual([[deletePath, { soil_ph: 6.5 }], [deletePath, { soil_ph: 6.5 }]]);
});
