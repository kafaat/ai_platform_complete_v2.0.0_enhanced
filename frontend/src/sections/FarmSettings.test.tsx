import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import SettingsPage from './SettingsPage';

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock('../services/api', () => ({ kongApi: api }));
vi.mock('../hooks/useConnectionStatus', () => ({ useConnectionStatus: () => false }));
vi.mock('./NotificationSettingsPage', () => ({ default: () => null }));
vi.mock('../components/sharing/SharingPanel', () => ({ default: () => null }));
vi.mock('../hooks/useApi', () => ({
  useAllServicesHealth: () => ({}),
  useFarms: () => ({ data: [{ farm_id: 'a', name: 'الأولى' }, { farm_id: 'b', name: 'الثانية' }] }),
}));

function rows(farm: string, version = 3, manage = true) {
  function row(key: string, label_ar: string, value: Record<string, number>, selectors: string[], maximum: number) {
    return {
      scope: 'farm', farm_id: farm, key, version, can_manage: manage, value,
      updated_by: 'user-1', updated_at: '2026-12-15T12:00:00Z',
      definition: { label_ar, selectors, maximum, unit: 'وحدة', minimum: key === 'advice_max_age_hours' ? 1 : 0,
        integer: key === 'advice_max_age_hours', minimum_exclusive: key === 'irrigation_min_efficiency_pct',
        selector_maximum: key === 'advice_max_age_hours' ? { irrigation: 24 } : {} },
    };
  }
  return [
    row('irrigation_min_efficiency_pct', 'الكفاءة', { drip: farm === 'a' ? 85 : 79, pivot: 70 }, ['drip', 'pivot'], 100),
    row('advice_max_age_hours', 'العمر', {}, ['irrigation'], 72),
    row('sensor_difference', 'الحساس', {}, ['soil_moisture'], 100),
    row('ndvi_change', 'التغير', {}, ['absolute'], 2),
  ];
}

function login(role: string) {
  const user = { id: 8, role, email: 'user@example.invalid', tenant_id: 'tenant' };
  sessionStorage.setItem('sahool_access_token', 'sample');
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: 'tenant', user, isAuthenticated: true, isDemoMode: false, token: 'sample' });
}
function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
function open() {
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'المزرعة' }));
  expect(api.get).not.toHaveBeenCalled();
  change('المزرعة', 'a');
  return client;
}
beforeEach(() => {
  login('manager');
  api.get.mockReset().mockImplementation((_path, { params }) => ({ data: rows(params.farm_id) }));
  api.put.mockReset();
});

it('sends one complete versioned group under the same account and reads back the accepted version', async () => {
  api.put.mockResolvedValue({ data: { ...rows('a', 4)[0], value: { drip: 86.5, pivot: 70 } } });
  open();
  expect(await screen.findByLabelText('التنقيط')).toHaveValue('85');
  expect(api.get).toHaveBeenCalledWith('/api/v1/settings', expect.objectContaining({ params: { scope: 'farm', farm_id: 'a' } }));
  expect(screen.getByText(/حفظ المدة لا يفعّل/)).toBeInTheDocument();
  change('التنقيط', '٨٦٫٥');
  fireEvent.click(screen.getByText('حفظ الكفاءة'));
  await screen.findByText('تم حفظ الإعداد.');
  expect(api.put).toHaveBeenCalledExactlyOnceWith('/api/v1/settings', {
    scope: 'farm', farm_id: 'a', key: 'irrigation_min_efficiency_pct', value: { drip: 86.5, pivot: 70 }, expected_version: 3,
  }, { expectedAuthScope: '["tenant","8"]' });
  expect(screen.getByLabelText('التنقيط')).toHaveValue('86.5');
  expect(screen.getByText(/الإصدار 4/)).toBeInTheDocument();
});

it('distinguishes zero and unset, validates limits, and clears only fields deliberately removed', async () => {
  api.put.mockResolvedValue({ data: { ...rows('a', 4)[0], value: {} } });
  open();
  await screen.findByLabelText('التنقيط');
  change('الري', '25');
  expect(screen.getByText('حفظ العمر')).toBeDisabled();
  change('الري', '2.5');
  expect(screen.getByText('حفظ العمر')).toBeDisabled();
  change('الري', '24');
  expect(screen.getByText('حفظ العمر')).toBeEnabled();
  change('رطوبة التربة', '0');
  expect(screen.getByText('حفظ الحساس')).toBeEnabled();
  change('التنقيط', '0');
  expect(screen.getByText('حفظ الكفاءة')).toBeDisabled();
  change('التنقيط', '');
  change('الري المحوري', '');
  fireEvent.click(screen.getByText('حفظ الكفاءة'));
  await screen.findByText('تم حفظ الإعداد.');
  expect(api.put.mock.calls[0][1].value).toEqual({});
});

it('drops drafts on farm or role changes and respects server read-only responses', async () => {
  open();
  await screen.findByLabelText('التنقيط');
  change('التنقيط', '89');
  api.get.mockResolvedValueOnce({ data: rows('b', 1, false) });
  change('المزرعة', 'b');
  expect(await screen.findByLabelText('التنقيط')).toHaveValue('79');
  expect(screen.getByLabelText('التنقيط')).toBeDisabled();
  act(() => login('agronomist'));
  change('المزرعة', 'a');
  expect(await screen.findByLabelText('التنقيط')).toBeDisabled();
  expect(screen.queryByText('حفظ الكفاءة')).toBeNull();
  expect(screen.queryByText('سجل التغييرات')).toBeNull();
  expect(api.put).not.toHaveBeenCalled();
});

it('keeps a conflicted draft locked until the user fetches the latest revision', async () => {
  api.put.mockRejectedValue({ response: { status: 409 } });
  open();
  await screen.findByLabelText('التنقيط');
  change('التنقيط', '77');
  fireEvent.click(screen.getByText('حفظ الكفاءة'));
  await screen.findByText(/تغيّر هذا الإعداد/);
  expect(screen.getByLabelText('التنقيط')).toHaveValue('77');
  expect(screen.getByText('حفظ الكفاءة')).toBeDisabled();
  api.get.mockResolvedValueOnce({ data: rows('a', 6) });
  fireEvent.click(screen.getByText(/تجاهل المسودة/));
  await screen.findAllByText(/الإصدار 6/);
  expect(screen.getByLabelText('التنقيط')).toHaveValue('85');
  expect(api.put).toHaveBeenCalledTimes(1);
});

it('never silently rebases a draft on top of a background refresh', async () => {
  const client = open();
  await screen.findByLabelText('التنقيط');
  change('التنقيط', '80');
  api.get.mockResolvedValueOnce({ data: rows('a', 4) });
  await act(() => client.invalidateQueries());
  await screen.findByText(/تغيّر هذا الإعداد/);
  expect(screen.getByText('حفظ الكفاءة')).toBeDisabled();
});

it.each([{ data: [] }, { data: rows('b') }, { data: [{ scope: 'farm', key: 'legacy' }] }])('rejects missing or incorrectly scoped results', async ({ data }) => {
  api.get.mockResolvedValueOnce({ data });
  open();
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('تعذّرت قراءة إعدادات المزرعة'));
  expect(screen.queryByText('حفظ الكفاءة')).toBeNull();
  expect(screen.queryByText('سجل التغييرات')).toBeNull();
});

it('loads one scoped revision on demand and refuses a mismatched history row', async () => {
  open();
  await screen.findByLabelText('التنقيط');
  const revision = { farm_id: 'a', key: 'irrigation_min_efficiency_pct', version: 3, before: { drip: 80 }, after: { drip: 85 }, unit: '٪' };
  api.get.mockResolvedValueOnce({ data: [revision] });
  fireEvent.click(screen.getAllByText('سجل التغييرات')[0]);
  await screen.findByText(/من 80 إلى 85/);
  expect(api.get.mock.calls[1][1].params).toEqual({ scope: 'farm', farm_id: 'a', history_key: revision.key, version: 3 });
  api.get.mockResolvedValueOnce({ data: [{ ...revision, version: 2, farm_id: 'b' }] });
  fireEvent.click(screen.getByText('السابق'));
  await screen.findByText('تعذّرت قراءة السجل.');
  expect(screen.queryByText(/من 80 إلى 85/)).toBeNull();
});
