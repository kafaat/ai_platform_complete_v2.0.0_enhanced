import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { today } from '../lib/harvestEntry';
import { kongApi } from '../services/api';
import EquipmentPage from './EquipmentPage';
import TasksPage from './TasksPage';

// The screens have tests of their own: here only where they stand and what the page gives them.
vi.mock('./FarmAssets', () => ({ FarmAssets: (props: object) => <output>{JSON.stringify(props)}</output> }));
vi.mock('./AsBuiltEntry', () => ({ AsBuiltEntry: (props: object) => <output>{JSON.stringify(props)}</output> }));

beforeEach(() => {
  const user = { id: '6', email: 'a@example.test', role: 'owner', tenant_id: 'tenant', full_name: 'A' } as never;
  sessionStorage.setItem('sahool_access_token', 'fixture-token');
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({ token: 'fixture-token', tenantId: 'tenant', isAuthenticated: true, isDemoMode: false, user }));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false }));
});
const page = (what: ReactElement) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{what}</QueryClientProvider>);

it('the equipment page shows the farm’s assets, and tells them when its own records could not be read', async () => {
  vi.spyOn(kongApi, 'get').mockRejectedValue(new Error('network'));
  page(<EquipmentPage />);
  expect(screen.getByText(JSON.stringify({ equipmentFailed: false }))).toBeInTheDocument();
  expect(await screen.findByText(JSON.stringify({ equipmentFailed: true }))).toBeInTheDocument();
});

it('a finished repair is sent as done, so the server can return the equipment to work', async () => {
  vi.spyOn(kongApi, 'get').mockImplementation(async path => ({ data: path.endsWith('/maintenance') ? [] : [
    { equipment_id: 'pump', name: 'مضخة', type: 'pump', status: 'broken' },
  ] }));
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { maintenance_id: 'm', message_ar: '' } });
  page(<EquipmentPage />);
  fireEvent.click(await screen.findByRole('button', { name: 'مضخة' }));
  fireEvent.click(await screen.findByRole('button', { name: /تسجيل صيانة/ }));
  const [kind, status] = screen.getAllByRole('combobox').slice(-2);
  fireEvent.change(kind, { target: { value: 'repair' } });
  expect(screen.queryByText(/إصلاحٌ أُنجز يعيد/)).not.toBeInTheDocument();
  fireEvent.change(status, { target: { value: 'done' } });
  expect(screen.getByText(/إصلاحٌ أُنجز يعيد/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'حفظ الصيانة' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith(
    '/api/v1/equipment/pump/maintenance', { kind: 'repair', status: 'done' }, expect.anything()));

  // A performed date alone says it is done; not for a breakdown, nor for a day still to come.
  // The date is typed before the kind is picked, so the order must not matter.
  for (const [what, performed_date, sent] of [
    ['repair', '2026-12-26', 'done'],
    ['repair', today(), 'done'],
    ['repair', '2999-01-01', 'planned'],
    ['breakdown', '2026-12-26', 'planned'],
  ]) {
    fireEvent.click(await screen.findByRole('button', { name: /تسجيل صيانة/ }));
    fireEvent.change(screen.getByLabelText(/تاريخ التنفيذ/), { target: { value: performed_date } });
    fireEvent.change(screen.getAllByRole('combobox').slice(-2)[0], { target: { value: what } });
    fireEvent.click(screen.getByRole('button', { name: 'حفظ الصيانة' }));
    await waitFor(() => expect(post).toHaveBeenLastCalledWith(
      '/api/v1/equipment/pump/maintenance', { kind: what, status: sent, performed_date }, expect.anything()));
  }

  // What was said of a repair is not said of a breakdown, nor the other way: kept, "done" left the
  // broken asset "operational". "Not done yet" is kept, and a breakdown that is over can be said so.
  for (const [steps, kindSent, sent] of [
    [['repair', 'done', 'breakdown'], 'breakdown', 'planned'],
    [['breakdown', 'done', 'repair'], 'repair', 'planned'],
    [['breakdown', 'done'], 'breakdown', 'done'],
    [['repair', 'done', 'inspection'], 'inspection', 'done'],
  ] as const) {
    fireEvent.click(await screen.findByRole('button', { name: /تسجيل صيانة/ }));
    for (const step of steps) {
      const box = screen.getAllByRole('combobox').slice(-2)[step === 'done' ? 1 : 0];
      fireEvent.change(box, { target: { value: step } });
    }
    fireEvent.click(screen.getByRole('button', { name: 'حفظ الصيانة' }));
    await waitFor(() => expect(post).toHaveBeenLastCalledWith(
      '/api/v1/equipment/pump/maintenance', { kind: kindSent, status: sent }, expect.anything()));
  }
  // With a day already past, "not done yet" is still what the person said.
  const performed_date = '2026-12-26';
  fireEvent.click(await screen.findByRole('button', { name: /تسجيل صيانة/ }));
  fireEvent.change(screen.getByLabelText(/تاريخ التنفيذ/), { target: { value: performed_date } });
  for (const [box, value] of [[-2, 'repair'], [-1, 'planned'], [-2, 'breakdown'], [-2, 'repair']] as const) {
    fireEvent.change(screen.getAllByRole('combobox').slice(box)[0], { target: { value } });
  }
  fireEvent.click(screen.getByRole('button', { name: 'حفظ الصيانة' }));
  await waitFor(() => expect(post).toHaveBeenLastCalledWith(
    '/api/v1/equipment/pump/maintenance', { kind: 'repair', status: 'planned', performed_date }, expect.anything()));
});

it('an inspection task offers the as-built entry for its own field, and another task does not', async () => {
  const task = { task_type: 'scouting', status: 'completed' };
  vi.spyOn(kongApi, 'get').mockImplementation(async () => ({ data: { tasks: [
    { ...task, task_id: 'inspection', field_id: 'wheat', source_scouting_pin_id: 'pin' },
    { ...task, task_id: 'plain', field_id: 'corn', source_scouting_pin_id: null },
  ] } }));
  page(<TasksPage />);
  expect(await screen.findByText(JSON.stringify({ fieldId: 'wheat', taskId: 'inspection' }))).toBeInTheDocument();
  expect(screen.queryByText(/"taskId":"plain"/)).not.toBeInTheDocument();
});
