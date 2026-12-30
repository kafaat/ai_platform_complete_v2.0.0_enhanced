import { it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import WaterSourceSelector from './WaterSourceSelector';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => ({ options: [{ id: 'f', name: 'غرب' }] }) }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['user', 'tenant', 1] }));
vi.mock('../lib/authStorage', () => ({ getAuthScope: () => 'session' }));

const view = {
  field_id: 'f', farm_id: 'farm', revision: 'one', can_manage: true,
  sources: [{ name: 'قناة', selectable: true, source_id: 'a' }], assignments: [],
};
function open() {
  render(<WaterSourceSelector />);
  expect(api.get).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('حقل الربط'), { target: { value: 'f' } });
}
beforeEach(() => { api.get.mockReset().mockResolvedValue({ data: view }); api.post.mockReset(); });

it('aborts the pending read when the selected field is cleared', async () => {
  api.get.mockReturnValueOnce(new Promise(() => {}));
  open();
  const { signal } = api.get.mock.calls[0][1];
  expect(signal.aborted).toBe(false);
  fireEvent.change(screen.getByLabelText('حقل الربط'), { target: { value: '' } });
  expect(signal.aborted).toBe(true);
  expect(screen.queryByText('الربط الساري')).toBeNull();
});

it('D01 keeps registration separate and reuses the key only on identical retry', async () => {
  open();
  fireEvent.click(await screen.findByText('تسجيل مصدر للمزرعة'));
  for (const [label, value] of [['اسم المصدر', 'مطر'], ['نوع المصدر', 'rainwater'], ['الحد الأعلى', '2'], ['مرجع الحد', 'ref']]) {
    fireEvent.change(screen.getByLabelText(new RegExp(label)), { target: { value } });
  }
  api.post.mockRejectedValueOnce(Error()).mockResolvedValueOnce({ data: {
    status: 'registered', field_id: 'f', revision: 'two', source_id: 'b',
  } });
  fireEvent.click(screen.getByText('تسجيل المصدر'));
  await screen.findByText(/تعذّر تأكيد/);
  api.get.mockResolvedValueOnce({ data: { ...view, sources: [...view.sources, { source_id: 'b', name: 'مطر', selectable: true }] } });
  fireEvent.click(screen.getByText('تسجيل المصدر'));
  expect((await screen.findByLabelText('مطر') as HTMLInputElement).checked).toBe(false);
  expect(api.post.mock.calls[0][2].headers['Idempotency-Key']).toBeTruthy();
  expect(api.post.mock.calls[0]).toEqual(api.post.mock.calls[1]);
  expect(api.post.mock.calls[0][1]).toEqual({ source_action: 'register', name: 'مطر',
    source_type: 'rainwater', maximum_allowed_ec_ds_m: '2', limit_ref: 'ref' });
  expect(api.get).toHaveBeenCalledTimes(2);
});

it('D01 binds a named source to the last read version and fails closed if readback fails', async () => {
  open();
  fireEvent.click(await screen.findByLabelText('قناة'));
  const button = screen.getByText('حفظ الربط') as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText(/حصة قناة/), { target: { value: '1' } });
  api.post.mockResolvedValue({ data: { status: 'assigned', field_id: 'f', revision: 'two', source_ids: ['a'] } });
  api.get.mockRejectedValueOnce(Error());
  fireEvent.click(button);
  await waitFor(() => expect(api.post).toHaveBeenCalledWith('/api/v1/fields/f/water-ledger', {
    source_action: 'replace_mix', expected_revision: 'one', sources: [{ source_id: 'a', mixing_ratio: 1 }],
  }, expect.objectContaining({ expectedAuthScope: 'session' })));
  await screen.findByText(/تعذّر التحقق/);
  expect(screen.queryByText('حفظ الربط')).toBeNull();
});
