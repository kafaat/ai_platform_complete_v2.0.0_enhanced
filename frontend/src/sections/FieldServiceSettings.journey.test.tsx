import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { getAuthScope } from '../lib/authStorage';
import { kongApi } from '../services/api';
import FieldServicesGate from './FieldServicesGate';
import SettingsPage from './SettingsPage';

const session = vi.hoisted(() => ({ role: 'manager' }));
vi.mock('../lib/authStorage', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/authStorage')>()),
  getAuthScope: vi.fn(() => JSON.stringify(['tenant', 'user'])),
}));
const options = vi.hoisted(() => vi.fn());
const farms = vi.hoisted(() => vi.fn());
vi.mock('../hooks/useFieldIntegrations', () => ({ useFieldIntegrations: options }));
vi.mock('../hooks/useAuth', () => ({
  useAuthStore: () => ({ user: { role: session.role } }),
  useAuthSessionQueryIdentity: () => ['tenant', 'user', session.role, 1],
}));
vi.mock('../hooks/useApi', () => ({
  useAllServicesHealth: () => ({ data: [], isLoading: false, refetch: vi.fn() }),
  useFarms: farms,
}));
vi.mock('../hooks/useConnectionStatus', () => ({ useConnectionStatus: () => true }));
vi.mock('./NotificationSettingsPage', () => ({ default: () => null }));
vi.mock('../components/sharing/SharingPanel', () => ({ default: () => null }));
vi.mock('./FieldServiceTools', () => ({ default: () => <div>أدوات مفعّلة</div> }));

const field = 'حقل 2';
const season = 's&4';
const setup = 'مراجعة ربط خدمات المزرعة لهذا الحقل';
const key = 'links.field_services';
const integration = (enabled: boolean) => ({
  data: { field_id: field, farm_id: 'south', links: { field_services: enabled } },
});
const setting = {
  key, label_ar: 'أدوات تشغيل الحقل', value: 0, version: 7, minimum: 0, maximum: 1,
  used_by_ar: 'متابعة الطقس والري', decided_by: null, problem: null,
};
const data = {
  farm_id: 'south', can_manage: true,
  settings: [setting, { ...setting, key: 'links.other', label_ar: 'خدمة أخرى' }],
  history: [{ key: 'links.other', changed_by: 'سجل خاص' }],
};
const get = vi.spyOn(kongApi, 'get');
const put = vi.spyOn(kongApi, 'put');

function Settings() {
  const { search } = useLocation();
  return <SettingsPage key={search} search={search} />;
}

function mount(initial = '/field') {
  const client = new QueryClient();
  return render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[initial]}>
      <Routes>
        <Route path="/field" element={<FieldServicesGate fieldId={field} seasonId={season} />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/fields/:fieldId/workspace" element={<FieldServicesGate fieldId={field} seasonId={season} />} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>);
}

beforeEach(() => {
  session.role = 'manager';
  vi.mocked(getAuthScope).mockReturnValue(JSON.stringify(['tenant', 'user']));
  options.mockReset().mockReturnValue(integration(false));
  farms.mockReset().mockReturnValue({
    data: [{ farm_id: 'north', name: 'الشمال' }, { farm_id: 'south', name: 'الجنوب' }],
  });
  get.mockReset().mockResolvedValue({ data });
  put.mockReset().mockResolvedValue({ data: {} });
});
afterEach(cleanup);

it('rechecks farm membership and returns to the selected field and season after a confirmed change', async () => {
  mount();
  const link = screen.getByRole('link', { name: setup });
  expect(link.getAttribute('href')).not.toContain('south');
  fireEvent.click(link);
  expect(await screen.findByText('الجنوب')).toBeVisible();
  expect(screen.queryByText('الشمال')).toBeNull();
  expect(options).toHaveBeenLastCalledWith(field);
  expect(get).toHaveBeenCalledWith('/api/v1/settings', expect.objectContaining({ params: { farm_id: 'south' } }));
  expect(screen.queryByText('خدمة أخرى')).toBeNull();
  expect(screen.queryByText(/سجل خاص/)).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: 'تعديل أدوات تشغيل الحقل' }));
  const save = screen.getByRole('button', { name: 'حفظ' });
  expect(save).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/حالة الربط/), { target: { value: '1' } });
  fireEvent.change(screen.getByLabelText('من قرّرها ومستنده'), { target: { value: 'مدير المزرعة' } });
  get.mockResolvedValue({ data: { ...data, settings: [{ ...setting, value: 1, version: 8 }] } });
  options.mockReturnValue(integration(true));
  fireEvent.click(save);
  await waitFor(() => expect(put).toHaveBeenCalledOnce());
  expect(put.mock.calls[0][2]).toEqual({ expectedAuthScope: getAuthScope() });
  expect(put.mock.calls[0].slice(0, 2)).toEqual(['/api/v1/settings', {
    scope: 'farm', farm_id: 'south', expected_version: 7, key, value: { value: 1, decided_by: 'مدير المزرعة' },
  }]);
  expect(await screen.findByText('مفعّل')).toBeVisible();
  const back = screen.getByRole('link', { name: 'العودة إلى تشغيل الحقل' });
  expect(back).toHaveAttribute('href', '/fields/' + encodeURIComponent(field) + '/workspace?tab=operations&season_id=s%264');
  fireEvent.click(back);
  const tools = screen.getByRole('button', { name: 'فتح أدوات تشغيل الحقل' });
  expect(screen.queryByText('أدوات مفعّلة')).toBeNull();
  fireEvent.click(tools);
  expect(await screen.findByText('أدوات مفعّلة')).toBeVisible();
});

it('does not fall back to a single unrelated farm or trust an injected farm selection', () => {
  farms.mockReturnValue({ data: [{ farm_id: 'north', name: 'الشمال' }] });
  mount('/settings?field_services=' + encodeURIComponent(field) + '&farm_id=north');
  expect(screen.getByRole('alert')).toHaveTextContent('تعذّر تأكيد المزرعة');
  expect(get).not.toHaveBeenCalled();
  expect(put).not.toHaveBeenCalled();
});

it('cannot navigate to settings with an operational role', () => {
  session.role = 'worker';
  mount();
  expect(screen.getByText(/اطلب من مسؤول/)).toBeVisible();
  expect(screen.queryByRole('link')).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it('leaves a non-manager in read-only mode even when the settings route is available', async () => {
  get.mockResolvedValue({ data: { ...data, can_manage: false } });
  mount();
  fireEvent.click(screen.getByRole('link', { name: setup }));
  await screen.findByText(/يمكنك العرض فقط/);
  expect(screen.queryByRole('button', { name: /تعديل/ })).toBeNull();
  expect(put).not.toHaveBeenCalled();
});

it('never shows the manager controls for an unconfirmed field or offline grant', () => {
  options.mockReturnValue({ ...integration(true), isPaused: true });
  mount();
  expect(screen.getByRole('status')).toHaveTextContent('الاتصال متوقف');
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.queryByRole('link')).toBeNull();
});

it('does not submit a pending farm decision after the active account changes', async () => {
  mount();
  fireEvent.click(screen.getByRole('link', { name: setup }));
  fireEvent.click(await screen.findByRole('button', { name: 'تعديل أدوات تشغيل الحقل' }));
  fireEvent.change(screen.getByLabelText('من قرّرها ومستنده'), { target: { value: 'قرار سابق' } });
  vi.mocked(getAuthScope).mockReturnValue(JSON.stringify(['tenant', 'other']));
  fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  expect(put).not.toHaveBeenCalled();
  expect(get.mock.calls[1][1]).toMatchObject({ expectedAuthScope: getAuthScope() });
  expect(screen.queryByDisplayValue('قرار سابق')).toBeNull();
});

it('keeps the return route available when the field was reassigned or access changed', async () => {
  const refetch = vi.fn();
  options.mockReturnValueOnce(integration(false)).mockReturnValue({ isError: true, refetch });
  mount();
  fireEvent.click(screen.getByRole('link', { name: setup }));
  expect(screen.getByRole('alert')).toHaveTextContent('تعذّر التحقق من مزرعة الحقل');
  expect(screen.getByRole('link', { name: 'العودة إلى تشغيل الحقل' })).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'إعادة المحاولة' }));
  expect(refetch).toHaveBeenCalledOnce();
  expect(get).not.toHaveBeenCalled();
  expect(put).not.toHaveBeenCalled();
});
