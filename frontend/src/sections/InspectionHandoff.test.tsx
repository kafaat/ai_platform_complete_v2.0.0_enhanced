import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { InspectionHandoff } from './InspectionHandoff';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token:null, tenantId:null, user:null, isAuthenticated:false, isDemoMode:false }));
});
const original = {
  revision: 0, accepted: false, assigned_to: '1', assigned_by: '6', initial_assignee: '1',
  assigned_at: '2026-11-12T06:30:00Z', events: [], can_accept: false, can_reassign: false, can_submit:false, can_review:false,
};
const path = '/api/v1/field-tasks/fields/wheat/tasks/t1/handoff';

function open(state: typeof original) {
  authenticatedOwner();
  vi.spyOn(kongApi, 'get').mockImplementation(async url => ({data: url === path ? state : {
    assignees: [{id: 1, full_name:'الحالي'}, {id:5, full_name:'البديل'}],
  }}));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <InspectionHandoff fieldId="wheat" taskId="t1" tenant="tenant" />
  </QueryClientProvider>);
}

it('displays worker acceptance only after the server confirms the revision', async () => {
  open({...original, can_accept:true});
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({data:{...original, accepted:true, revision:1}});
  fireEvent.click(await screen.findByRole('button', {name:'تأكيد استلام الزيارة'}));
  await screen.findByText(/قَبِل التكليف/);
  expect(post).toHaveBeenCalledWith(path + '/accept', {expected_revision:0}, {expectedAuthScope:expectedScope});
  expect(screen.queryByRole('button', {name:'إعادة إسناد الزيارة'})).not.toBeInTheDocument();
});

it('requires a different user and reason and displays the saved transfer', async () => {
  open({...original, revision:1, can_reassign:true});
  const event = {revision:2,action:'reassign',assignee:'5',previous_assignee:'1',actor:'6',
    reason:'انتهاء الوردية',occurred_at:'2026-11-12T07:00:00Z'};
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({data:{...original,revision:2,assigned_to:'5',events:[event]}});
  await screen.findByRole('option', {name:'البديل'});
  expect(screen.queryByRole('option', {name:'الحالي'})).not.toBeInTheDocument();
  const button = screen.getByRole('button', {name:'إعادة إسناد الزيارة'});
  expect(button).toBeDisabled();
  fireEvent.change(screen.getByLabelText('المستلم البديل'), {target:{value:'5'}});
  expect(button).toBeDisabled();
  fireEvent.change(screen.getByLabelText('سبب إعادة الإسناد'), {target:{value:'انتهاء الوردية'}});
  fireEvent.click(button);
  await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/reassign',
    {expected_revision:1,assigned_to:5,reason:'انتهاء الوردية'}, {expectedAuthScope:expectedScope}));
  expect(await screen.findByText(/أعاد 6 الإسناد من 1 إلى 5/)).toBeInTheDocument();
});

it('requires a review comment and approves the exact submitted evidence version', async () => {
  const submit = {revision:4,action:'submit',assignee:'1',previous_assignee:'1',actor:'1',
    reason:'اصفرار',occurred_at:'2026-11-12T07:00:00Z',evidence_version:2};
  const evidence = {version:2, photo_evidence_id:null, photo_content_sha256:null, equipment_id:'eqp_pump_a'};
  open({...original, revision:4, can_review:true, events:[submit], evidence:[evidence]} as unknown as typeof original);
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({data:{...original, revision:5}});
  const approve = await screen.findByRole('button', {name:'اعتماد نتيجة التفتيش'});
  expect(screen.getByText(/نسخة بانتظار المراجعة 2.*المعدّة المصرّح بها: eqp_pump_a/)).toBeInTheDocument();
  expect(approve).toBeDisabled();
  expect(screen.queryByRole('button', {name:'رفع النتيجة للمراجعة'})).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('تعليق المراجع'), {target:{value:'تم التحقق'}});
  fireEvent.click(approve);
  await waitFor(() => expect(post).toHaveBeenCalledWith(path+'/finding',
    {action:'approve', reason:'تم التحقق', expected_revision:4, evidence_version:2}, {expectedAuthScope:expectedScope}));
});

it('keeps the approved version visible, marks a later photo record as pending and submits it by id', async () => {
  const v1 = {version:1, photo_evidence_id:null, photo_content_sha256:null, notes:'اصفرار'};
  const v2 = {version:2, photo_evidence_id:'e-2', photo_content_sha256:'b'.repeat(64), notes:'اصفرار'};
  open({...original, revision:3, accepted:true, can_submit:true, evidence:[v1, v2], approved_evidence:v1, current_evidence:v2,
    evidence_approved:false, evidence_pending_review:true} as typeof original);
  expect(await screen.findByText(/النسخة المعتمدة 1 · بلا صورة/)).toBeInTheDocument();
  expect(screen.getByText(/نسخة بانتظار المراجعة 2 · صورة الدبوس bbbbbbbbbbbb/)).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('لا تُغلق الزيارة قبل اعتماد النسخة الجديدة');
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({data:{...original, revision:4}});
  fireEvent.change(screen.getByLabelText('نتيجة التفتيش والملاحظات'), {target:{value:'مع الصورة'}});
  fireEvent.change(screen.getByLabelText(/معرّف المعدّة/), {target:{value:'eqp_pump_a'}});
  fireEvent.click(screen.getByRole('button', {name:'رفع النتيجة للمراجعة'}));
  await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/finding',
    {action:'submit', reason:'مع الصورة', notes:'مع الصورة', expected_revision:3, photo_evidence_id:'e-2', equipment_id:'eqp_pump_a'}, {expectedAuthScope:expectedScope}));
});

it('shows both declared equipment IDs when only the equipment changed after approval', async () => {
  const approved = {version:1, photo_evidence_id:null, photo_content_sha256:null, notes:'فحص', equipment_id:'pump_a'};
  const submitted = {...approved, version:2, equipment_id:'pump_b'};
  open({...original, approved_evidence:approved, current_evidence:submitted,
    evidence_pending_review:true} as typeof original);
  expect(await screen.findByText(/النسخة المعتمدة 1.*فحص.*pump_a/)).toBeInTheDocument();
  expect(screen.getByText(/نسخة بانتظار المراجعة 2.*فحص.*pump_b/)).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('الملاحظات أو الصورة أو المعدّة');
});

it('requires a new review for changed notes even when neither evidence version has a photo', async () => {
  const v1 = {version:1, photo_evidence_id:null, photo_content_sha256:null, notes:'فحص أول'};
  const v2 = {version:2, photo_evidence_id:null, photo_content_sha256:null, notes:'ملاحظات محدثة'};
  open({...original, revision:4, accepted:true, review_state:'submit', evidence:[v1, v2],
    approved_evidence:v1, current_evidence:v2, evidence_approved:false, evidence_pending_review:true} as typeof original);
  expect(await screen.findByText(/النسخة المعتمدة 1 · بلا صورة · فحص أول/)).toBeInTheDocument();
  expect(screen.getByText(/نسخة بانتظار المراجعة 2 · بلا صورة · ملاحظات محدثة/)).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('الملاحظات أو الصورة');
  expect(screen.getByRole('status')).toHaveTextContent('لا تُغلق الزيارة قبل اعتماد النسخة الجديدة');
});

const equipmentPath = '/api/v1/equipment';
const approvedAsset = {version:1, photo_evidence_id:null, photo_content_sha256:null,
  equipment_id:'eqp_pump_a', digest:'a'.repeat(64)};
const approvedState = {...original, revision:3, accepted:true, review_state:'approve',
  approved_evidence:approvedAsset, current_evidence:approvedAsset,
  evidence:[approvedAsset], evidence_approved:true,
  approved_equipment_reference:{equipment_id:approvedAsset.equipment_id, evidence_version:1,
    digest:approvedAsset.digest, approval_revision:3}};
const owner = {id:6, email:'fixture@example.invalid', role:'owner' as const, tenant_id:'tenant'};
const expectedScope = JSON.stringify(['tenant', '6']);
function authenticatedOwner(token = 'fixture-token') {
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(owner));
  act(() => useAuthStore.setState({token, tenantId:'tenant', isAuthenticated:true, isDemoMode:false, user:owner}));
}
const maintenancePath = equipmentPath + '/eqp_pump_a/maintenance';
function openApprovedEquipment(state = approvedState, assets: unknown = [{equipment_id:'eqp_pump_a',name:'مضخة الحقل'}], maintenance: unknown = []) {
  authenticatedOwner();
  const get = vi.spyOn(kongApi,'get').mockImplementation(async url => {
    if (url === path) return {data:state};
    if (url === equipmentPath) {
      if (assets instanceof Error) throw assets;
      return {data:assets};
    }
    if (url === maintenancePath) {
      if (maintenance instanceof Error) throw maintenance;
      return {data:maintenance};
    }
    throw new Error('unexpected path');
  });
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <InspectionHandoff fieldId="wheat" taskId="t1" tenant="tenant" />
  </QueryClientProvider>);
  return get;
}

it('reads the exact approved asset from the existing equipment owner without creating a maintenance order', async () => {
  const post = vi.spyOn(kongApi,'post');
  const get = openApprovedEquipment();
  expect(await screen.findByText(/مطابقة سجل المعدّات: مضخة الحقل/)).toBeInTheDocument();
  expect(get).toHaveBeenCalledWith(equipmentPath, expect.objectContaining({signal:expect.anything()}));
  expect(screen.getByText(/لا يُنشئ أمر صيانة ولا يمنح إذن تشغيل/)).toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it('does not present a historical approval as current or fetch its declared equipment', async () => {
  const get = openApprovedEquipment({...approvedState, evidence_approved:false});
  expect(await screen.findByText(/الاعتماد السابق لا يثبت صلاحية الدليل الحالي/)).toBeInTheDocument();
  expect(screen.queryByText('اعتُمدت النتيجة الفنية')).not.toBeInTheDocument();
  expect(get.mock.calls.some(([url]) => url === equipmentPath)).toBe(false);
});

it('does not infer ownership of a declared asset absent from the tenant equipment list', async () => {
  openApprovedEquipment(approvedState,[{equipment_id:'eqp_other', name:'معدّة أخرى'}]);
  expect(await screen.findByText(/لم تظهر المعدّة المصرّح بها في سجل معدات المستأجر/)).toBeInTheDocument();
  expect(screen.queryByText(/مطابقة سجل المعدّات:/)).not.toBeInTheDocument();
  expect(screen.queryByText('معدّة أخرى')).not.toBeInTheDocument();
});

it('does not treat an unavailable equipment read as a verified absence or a match', async () => {
  openApprovedEquipment(approvedState,new Error('forbidden'));
  expect(await screen.findByText(/تعذّر التحقق من المعدّة عبر سجل المالك/)).toBeInTheDocument();
  expect(screen.queryByText(/مطابقة سجل المعدّات:/)).not.toBeInTheDocument();
  expect(screen.queryByText(/لم تظهر المعدّة/)).not.toBeInTheDocument();
});

it('refuses to read a changed evidence digest even when the response says approved', async () => {
  const get = openApprovedEquipment({...approvedState,current_evidence:{...approvedAsset,digest:'b'.repeat(64)}});
  expect(await screen.findByText(/اعتُمدت النتيجة الفنية/)).toBeInTheDocument();
  expect(get.mock.calls.some(([url]) => url === equipmentPath)).toBe(false);
  expect(screen.queryByText(/مطابقة سجل المعدّات:/)).not.toBeInTheDocument();
});

it('removes the equipment readback when the authenticated tenant changes', async () => {
  const get = openApprovedEquipment();
  await screen.findByText(/مطابقة سجل المعدّات: مضخة الحقل/);
  const calls = get.mock.calls.filter(([url]) => url === equipmentPath).length;
  act(() => useAuthStore.setState({tenantId:'tenant-b', user:{id:7,email:'other@example.invalid',role:'owner',tenant_id:'tenant-b'}}));
  await waitFor(() => expect(screen.queryByText(/مطابقة سجل المعدّات:/)).not.toBeInTheDocument());
  expect(get.mock.calls.filter(([url]) => url === equipmentPath)).toHaveLength(calls);
});

it('does not read equipment without the current owner approval reference', async () => {
  const get = openApprovedEquipment({...approvedState, approved_equipment_reference:undefined} as unknown as typeof approvedState);
  await screen.findByText(/اعتُمدت النتيجة الفنية/);
  expect(get.mock.calls.some(([url]) => url === equipmentPath)).toBe(false);
  expect(screen.queryByText(/مطابقة سجل المعدّات:/)).not.toBeInTheDocument();
});

it('does not read equipment when the owner reference names a different approval revision', async () => {
  const get = openApprovedEquipment({...approvedState, approved_equipment_reference:{...approvedState.approved_equipment_reference, approval_revision:2}});
  await screen.findByText(/اعتُمدت النتيجة الفنية/);
  expect(get.mock.calls.some(([url]) => url === equipmentPath)).toBe(false);
});

const linkedMaintenance = {maintenance_id:'mnt_fixture_a', kind:'repair', status:'planned',
  inspection_reference:{field_id:'wheat',task_id:'t1',evidence_version:1,digest:approvedAsset.digest,approval_revision:3}};

it('reads the durable maintenance record from its owner and distinguishes a plan from completed work', async () => {
  const post = vi.spyOn(kongApi,'post');
  const get = openApprovedEquipment(approvedState, undefined, [linkedMaintenance]);
  expect(await screen.findByText(/صيانة مرتبطة بالتفتيش: mnt_fixture_a/)).toBeInTheDocument();
  expect(screen.getByText('الحالة: مخططة')).toBeInTheDocument();
  expect(get).toHaveBeenCalledWith(maintenancePath, expect.objectContaining({signal:expect.anything()}));
  expect(post).not.toHaveBeenCalled();
});

it('does not associate a legacy row or a different field, task, digest or approval revision', async () => {
  openApprovedEquipment(approvedState, undefined, [
    {...linkedMaintenance, inspection_reference:undefined},
    ...[{field_id:'other'},{task_id:'t2'},{digest:'b'.repeat(64)},{approval_revision:2},{evidence_version:2}].map(change =>
      ({...linkedMaintenance, inspection_reference:{...linkedMaintenance.inspection_reference,...change}})),
  ]);
  expect(await screen.findByText(/لم يرد سجل صيانة مطابق/)).toBeInTheDocument();
  expect(screen.queryByText(/صيانة مرتبطة بالتفتيش: /)).not.toBeInTheDocument();
});

it('fails closed on duplicate matching maintenance records', async () => {
  openApprovedEquipment(approvedState, undefined, [linkedMaintenance,{...linkedMaintenance,maintenance_id:'mnt_duplicate'}]);
  expect(await screen.findByText(/تعذّر التحقق من سجل الصيانة المرتبط/)).toBeInTheDocument();
  expect(screen.queryByText(/صيانة مرتبطة بالتفتيش: /)).not.toBeInTheDocument();
});

it('does not treat an unavailable maintenance owner as an empty result', async () => {
  openApprovedEquipment(approvedState, undefined, new Error('unavailable'));
  expect(await screen.findByText(/تعذّر التحقق من سجل الصيانة المرتبط/)).toBeInTheDocument();
  expect(screen.queryByText(/لم يرد سجل صيانة مطابق/)).not.toBeInTheDocument();
});

it('does not read maintenance for an unverified asset', async () => {
  const get = openApprovedEquipment(approvedState, []);
  await screen.findByText(/لم تظهر المعدّة المصرّح بها/);
  expect(get.mock.calls.some(([url]) => url === maintenancePath)).toBe(false);
});

it('hides a verified linked maintenance record after tenant switch', async () => {
  openApprovedEquipment(approvedState, undefined, [linkedMaintenance]);
  await screen.findByText(/صيانة مرتبطة بالتفتيش: mnt_fixture_a/);
  act(() => useAuthStore.setState({tenantId:'tenant-b',user:{id:7,email:'other@example.invalid',role:'owner',tenant_id:'tenant-b'}}));
  await waitFor(() => expect(screen.queryByText(/صيانة مرتبطة بالتفتيش: /)).not.toBeInTheDocument());
});

it('does not request the handoff or assignees for a tenant outside the current session', async () => {
  authenticatedOwner();
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({data:{...original,can_reassign:true}});
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <InspectionHandoff fieldId="wheat" taskId="t1" tenant="tenant-b" />
  </QueryClientProvider>);
  await act(async () => {});
  expect(get).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('سجل تسليم التفتيش')).not.toBeInTheDocument();
});

it('does not reuse the previous login handoff or edit form on same-account relogin', async () => {
  authenticatedOwner();
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({data:{...original,can_submit:true}});
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false,staleTime:Infinity}}})}>
    <InspectionHandoff fieldId="wheat" taskId="t1" tenant="tenant" />
  </QueryClientProvider>);
  const note = await screen.findByLabelText('نتيجة التفتيش والملاحظات');
  fireEvent.change(note, {target:{value:'old-login-only'}});
  get.mockResolvedValue({data:{...original,can_submit:true,revision:2}});
  authenticatedOwner('fixture-new-token');
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === path)).toHaveLength(2));
  expect(await screen.findByLabelText('نتيجة التفتيش والملاحظات')).toHaveValue('');
  expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({expectedAuthScope:expectedScope}));
});

it('ignores a delayed approval response from the prior login', async () => {
  authenticatedOwner();
  const get = vi.spyOn(kongApi,'get').mockResolvedValue({data:{...original,can_accept:true}});
  let complete!: (value: {data: typeof original}) => void;
  const post = vi.spyOn(kongApi,'post').mockImplementation(() =>
    new Promise(resolve => {complete = resolve;}));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <InspectionHandoff fieldId="wheat" taskId="t1" tenant="tenant" />
  </QueryClientProvider>);
  fireEvent.click(await screen.findByRole('button',{name:'تأكيد استلام الزيارة'}));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  get.mockResolvedValue({data:{...original,can_accept:false,revision:4}});
  authenticatedOwner('fixture-new-token');
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === path)).toHaveLength(2));
  await act(async () => complete({data:{...original,accepted:true,revision:1}}));
  expect(await screen.findByText(/بانتظار تأكيد الاستلام/)).toBeInTheDocument();
  expect(screen.queryByText(/قَبِل التكليف/)).not.toBeInTheDocument();
});
