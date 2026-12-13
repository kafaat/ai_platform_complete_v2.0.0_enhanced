import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { InspectionHandoff } from './InspectionHandoff';

const field = 'synthetic-pivot-a';
const task = 'a84f1200-2026-4a25-8b01-000000000001';
const equipment = 'pump-a';
const digest = 'a'.repeat(64);
const scope = JSON.stringify(['tenant-a', '6']);
const evidence = {version:2, photo_evidence_id:null, photo_content_sha256:null, equipment_id:equipment, digest};
const approved = {revision:5, accepted:true, review_state:'approve', assigned_to:'6', initial_assignee:'6',
  assigned_by:'6', assigned_at:'2026-11-12T06:30:00Z', events:[], can_submit:false, can_review:false,
  can_accept:false, can_reassign:false, evidence:[evidence], evidence_approved:true,
  approved_evidence:evidence, current_evidence:evidence,
  approved_equipment_reference:{equipment_id:equipment, evidence_version:2, digest, approval_revision:5}};
const reference = {field_id:field, task_id:task, evidence_version:2, digest, approval_revision:5};
const handoffPath = `/api/v1/field-tasks/fields/${field}/tasks/${task}/handoff`;
const maintenancePath = `/api/v1/equipment/${equipment}/maintenance`;
const action = 'طلب تسجيل خطة إصلاح مرتبطة بالتفتيش';
const ownerRecord = {maintenance_id:'mnt_fixture_a', kind:'repair', status:'planned', performed_date:null,
  inspection_reference:reference};

function login(role = 'owner', token = 'token-a', tenant = 'tenant-a') {
  const user = {id:6, email:'fixture@example.invalid', role, tenant_id:tenant};
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({token, tenantId:tenant, user, isAuthenticated:true, isDemoMode:false}));
}
function open(role = 'owner', initialRecords: unknown[] = []) {
  login(role);
  let latest = approved;
  let records = initialRecords;
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === handoffPath) return {data:latest};
    if (url === '/api/v1/equipment') return {data:[{equipment_id:equipment, name:'مضخة الحقل'}]};
    if (url === maintenancePath) return {data:records};
    throw new Error('unexpected GET');
  });
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    records = [ownerRecord];
    return {data:{maintenance_id:ownerRecord.maintenance_id, inspection_reference:reference}};
  });
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <InspectionHandoff fieldId={field} taskId={task} tenant="tenant-a" />
  </QueryClientProvider>);
  return {get, post, revoke:() => {latest = {...approved, evidence_approved:false};}};
}
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); sessionStorage.clear();
  act(() => useAuthStore.setState({token:null, tenantId:null, user:null, isAuthenticated:false, isDemoMode:false}));
});

it('creates only a planned repair after an explicit click and shows the owner readback', async () => {
  const {get, post} = open();
  const button = await screen.findByRole('button', {name:action});
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(button);
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  expect(get.mock.calls.filter(([url]) => url === handoffPath).length).toBeGreaterThanOrEqual(2);
  expect(post).toHaveBeenCalledWith(maintenancePath, {kind:'repair', status:'planned', inspection_reference:reference},
    expect.objectContaining({expectedAuthScope:scope, signal:expect.anything(),
      headers:{'Idempotency-Key':expect.stringMatching(/^[0-9a-f-]{36}$/)}}));
  expect(await screen.findByText(/صيانة مرتبطة بالتفتيش: mnt_fixture_a/)).toBeInTheDocument();
  expect(screen.queryByRole('button', {name:action})).not.toBeInTheDocument();
});

it('does not post if the owner withdrew the approval after it was rendered', async () => {
  const {get, post, revoke} = open();
  const button = await screen.findByRole('button', {name:action});
  revoke();
  fireEvent.click(button);
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === handoffPath).length).toBeGreaterThanOrEqual(2));
  await waitFor(() => expect(screen.queryByRole('button', {name:action})).not.toBeInTheDocument());
  expect(post).not.toHaveBeenCalled();
});

it.each(['viewer','worker','agronomist'])('keeps %s read-only', async role => {
  const {post} = open(role);
  await screen.findByText(/لم يرد سجل صيانة مطابق/);
  expect(screen.queryByRole('button', {name:action})).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it('does not offer a second plan when the exact owner record already exists', async () => {
  const {post} = open('owner', [ownerRecord]);
  await screen.findByText(/صيانة مرتبطة بالتفتيش: mnt_fixture_a/);
  expect(screen.queryByRole('button', {name:action})).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it('does not claim persistence from a POST acknowledgment without matching GET readback', async () => {
  const {post} = open();
  post.mockResolvedValue({data:{maintenance_id:ownerRecord.maintenance_id, inspection_reference:reference}});
  fireEvent.click(await screen.findByRole('button', {name:action}));
  await screen.findByText(/أُرسل الطلب؛ لم يتأكد سجل الصيانة بعد/);
  expect(screen.queryByText(/صيانة مرتبطة بالتفتيش: mnt_fixture_a/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', {name:action})).not.toBeInTheDocument();
});
