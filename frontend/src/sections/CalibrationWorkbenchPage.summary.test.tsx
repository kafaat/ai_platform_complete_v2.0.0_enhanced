import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api/client';
import { readCalibrationSummary } from '../services/api/calibrationSummary';
import CalibrationWorkbenchPage from './CalibrationWorkbenchPage';

const mutate = vi.hoisted(() => vi.fn());
vi.mock('../hooks/useApi', () => ({
  useRegionCalibration: () => ({}),
  useResolvedCalibration: () => ({}),
  useCalibrationOverrides: () => ({}),
  useCalibrationAudit: () => ({}),
  useProposeCalibrationValues: () => ({ mutate }),
  useSetRegionOverride: () => ({ mutate }),
  useDeleteRegionOverride: () => ({ mutate }),
  useApplyAdaptFromEvidence: () => ({ mutate }),
}));

const confirmed = {
  tenant_id: 't', model_id: 'm', feature_set_id: null, count: 2, scoped_only: true,
  authoritative: true, read_only: true, persisted: true, summary_only: true,
};
const title = 'ملخّص أدلة المعايرة للقراءة فقط';

function signIn(role: string, tenant = 't') {
  const user = { id: 8, email: 'test@example.org', role, tenant_id: tenant };
  useAuthStore.setState({ user, isAuthenticated: true, token: 'example', tenantId: tenant, isDemoMode: false });
}
function display(role = 'manager') {
  signIn(role);
  render(<CalibrationWorkbenchPage />);
  const toggle = screen.getByText(title);
  fireEvent.click(toggle);
  const panel = within(toggle.closest('details')!);
  const model = panel.getByLabelText('معرّف النموذج');
  fireEvent.change(model, { target: { value: ' m ' } });
  const read = () => fireEvent.click(panel.getByRole('button', {name: 'قراءة الملخّص'}));
  return { panel, read, model };
}

afterEach(() => {
  cleanup();
  useAuthStore.setState(useAuthStore.getInitialState());
  expect(mutate).not.toHaveBeenCalled();
  vi.restoreAllMocks();
});

it('reads a visible-farms summary for an explicit model and feature set, without evaluating or activating', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ status: 200, data: { ...confirmed, feature_set_id: 'f' } })
    .mockResolvedValueOnce({ status: 403, data: { detail: 'PRIVATE' } });
  const post = vi.spyOn(kongApi, 'post');
  const { panel, read } = display();
  expect(get).not.toHaveBeenCalled();
  fireEvent.change(panel.getByLabelText(/معرّف مجموعة السمات/), {target:{value:' f '}});
  read();
  expect(await panel.findByText(/عدد النتائج المتحقّقة المتاحة/)).toHaveTextContent('2');
  expect(panel.getByRole('status')).toHaveTextContent('العيّنة جزئية');
  expect(get).toHaveBeenCalledWith('/api/v1/learning/calibration-dataset', expect.objectContaining({
    expectedAuthScope:'["t","8"]', params:{model_id:'m',feature_set_id:'f',limit:500,summary_only:true},
  }));
  read();
  expect(await panel.findByRole('alert')).toHaveTextContent('صلاحية');
  expect(panel.queryByRole('status')).toBeNull();
  expect(screen.queryByText(/PRIVATE/)).toBeNull();
  expect(panel.getAllByRole('button')).toHaveLength(1);
  expect(post).not.toHaveBeenCalled();
});

it('does not turn an empty dataset or an unavailable source into successful evaluation', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({status:200,data:{...confirmed,count:0,scoped_only:false}})
    .mockResolvedValueOnce({status:503,data:{}});
  const { panel, read } = display('owner');
  read();
  expect(await panel.findByText(/لا توجد نتائج متحقّقة/)).toBeVisible();
  expect(get.mock.calls[0][1]?.params).toEqual({model_id:'m',limit:500,summary_only:true});
  read();
  expect(await panel.findByRole('alert')).toHaveTextContent('غير متاحة');
  expect(panel.queryByRole('status')).toBeNull();
});

it('discards late counts on input changes and clears the panel on account change', async () => {
  let release!: () => void;
  const get = vi.spyOn(kongApi,'get').mockImplementationOnce(async () => {
    await new Promise<void>(resolve => { release = resolve; });
    return {status:200,data:confirmed};
  }).mockResolvedValueOnce({status:200,data:{...confirmed,model_id:'m2',count:3}});
  const { panel, read, model } = display();
  read();
  fireEvent.change(model, {target:{value:'m2'}});
  expect(get.mock.calls[0][1]?.signal?.aborted).toBe(true);
  read();
  expect(await panel.findByText(/عدد النتائج المتحقّقة المتاحة/)).toHaveTextContent('3');
  await act(async () => release());
  expect(panel.getByRole('status')).toHaveTextContent('3');
  act(() => signIn('manager','new-tenant'));
  expect(screen.queryByText(/عدد النتائج المتحقّقة المتاحة/)).toBeNull();
  expect(screen.queryByDisplayValue('m2')).toBeNull();
});

it('keeps the summary hidden for an agronomist with workbench access but no learning permission', () => {
  signIn('agronomist');
  const get = vi.spyOn(kongApi, 'get');
  render(<CalibrationWorkbenchPage />);
  expect(screen.getByText('منضدة المعايرة')).toBeVisible();
  expect(screen.queryByText(title)).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it.each([
  {tenant_id:'foreign'}, {model_id:'other'}, {feature_set_id:'different'},
  {count:-1}, {count:501}, {count:'0'}, {authoritative:false}, {read_only:false},
  {persisted:false}, {summary_only:false}, {items:[{actual:'PRIVATE'}]}, {dataset_fingerprint:'PRIVATE'},
])('refuses a response without a scoped aggregate contract %o', async invalid => {
  vi.spyOn(kongApi, 'get').mockResolvedValueOnce({status:200,data:{...confirmed,...invalid}});
  const result = await readCalibrationSummary('m', null, 't', '["t","8"]', new AbortController().signal);
  expect(result).toEqual({state:'unverified'});
});
