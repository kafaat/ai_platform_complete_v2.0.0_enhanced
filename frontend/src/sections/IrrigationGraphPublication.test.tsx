import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { IrrigationGraphPublication } from './IrrigationGraphPublication';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const identity = vi.hoisted(() => ({
  scope: 't', authScope: 'session', token: 'token', session: ['t','manager','manager',1] as const,
}));
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => identity.session, useAuthStore: () => 'token' }));
vi.mock('../lib/inspectionSession', () => ({ inspectionScope: () => identity, assertInspectionSession: vi.fn() }));

it('gates project publication and recovers one receipt without authorizing dispatch', async () => {
  const id = crypto.randomUUID();
  const access = (graph: boolean) => ({ data: {
    tenant_id: 't', field_id: 'f', farm_id: 'farm', season_id: null, device_id: null,
    links: { graph, salinity: true, stress: false, leases: false, manual: false, observations: true, economics: true },
  } });
  api.get.mockResolvedValueOnce(access(false)).mockResolvedValue(access(true));
  api.post.mockRejectedValueOnce(new Error('lost response')).mockResolvedValue({ data: {
    tenant_id: 't', field_id: 'f', project_id: id, machine_id: id, status: 'blocked', capability_digest: 'a'.repeat(64),
  } });
  render(<IrrigationGraphPublication field="f" />);
  const check = () => fireEvent.click(screen.getByText('التحقق من إتاحة النشر'));
  check();
  await screen.findByRole('alert');
  expect(screen.queryAllByRole('textbox')).toHaveLength(0);
  check();
  const fields = await screen.findAllByRole('textbox');
  expect(fields).toHaveLength(6);
  for (const entry of fields) fireEvent.change(entry, { target: { value: id } });
  fireEvent.click(screen.getByText('نشر تقييم الأصول'));
  await screen.findByRole('alert');
  fireEvent.click(screen.getByText('استرداد نتيجة النشر'));
  await waitFor(() => expect(screen.getByRole('status').textContent).toContain('blocked'));
  expect(api.post).toHaveBeenCalledTimes(2);
  expect(api.post.mock.calls[0]).toEqual(api.post.mock.calls[1]);
  expect(api.post.mock.calls[0][0]).toBe(`/api/v1/irrigation/engineering/projects/${id}/capability-graph`);
  expect(api.post.mock.calls[0][2].headers['Idempotency-Key']).toBeTruthy();
});
