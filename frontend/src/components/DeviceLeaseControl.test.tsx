import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import DeviceLeaseControl from './DeviceLeaseControl';

const state = vi.hoisted(() => ({ user: 'one', enabled: false, post: vi.fn() }));
vi.mock('../services/api/client', () => ({ kongApi: { post: state.post } }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['tenant', state.user] }));
vi.mock('../hooks/useFieldIntegrations', () => ({
  useFieldIntegrations: () => ({ data: { links: { leases: state.enabled } } }),
}));
afterEach(() => {
  cleanup();
  state.post.mockReset();
  state.user = 'one';
  state.enabled = false;
});
it('requires the capability and both consents, drops the session when the account changes', async () => {
  const panel = <DeviceLeaseControl fieldId="f" deviceId="d" />;
  const screenView = render(panel);
  expect(state.post).not.toHaveBeenCalled();
  state.enabled = true;
  state.post.mockResolvedValueOnce({ data: { available: true } })
    .mockResolvedValueOnce({ data: { status: 'active', session_id: 'a'.repeat(32), expires_at: Date.now()/1000 + 60 } });
  screenView.rerender(<DeviceLeaseControl fieldId="f" deviceId="d" />);
  const btn = await screen.findByText('تزويد الجهاز بجلسة مؤقتة');
  fireEvent.click(screen.getByLabelText(/ربط هذا الجهاز/));
  expect(btn.hasAttribute('disabled')).toBe(true);
  fireEvent.click(screen.getByLabelText(/معالجة الصوت/));
  fireEvent.click(btn);
  await screen.findByText('إلغاء الجلسة');
  expect(state.post.mock.calls[1][1]).toEqual({
    action: 'grant', field_id: 'f', device_id: 'd', consent: true, voice_consent: true,
  });
  state.user = 'two';
  state.enabled = false;
  screenView.rerender(<DeviceLeaseControl fieldId="f" deviceId="d" />);
  expect(screen.queryByText('إلغاء الجلسة')).toBeNull();
  expect(state.post.mock.calls[2][2].expectedAuthScope).toBe('["tenant","one"]');
});

const active = () => ({
  data: { status: 'active', session_id: 'b'.repeat(32), expires_at: Date.now() / 1000 + 60 },
});

it('recovers the initial owner handle, closes it when switching devices and never re-grants', async () => {
  state.enabled = true;
  state.post.mockResolvedValueOnce(active()).mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ data: { available: true } }).mockResolvedValueOnce(active())
    .mockResolvedValueOnce({ data: { status: 'closed' } });
  const first = <DeviceLeaseControl fieldId="f" deviceId="d" />;
  const view = render(first);
  await screen.findByText('إلغاء الجلسة');
  view.rerender(<DeviceLeaseControl fieldId="f" deviceId="second" />);
  await screen.findByText('تزويد الجهاز بجلسة مؤقتة');
  expect(state.post.mock.calls[1][1]).toEqual({
    action: 'revoke', field_id: 'f', device_id: 'd', session_id: 'b'.repeat(32),
  });
  view.rerender(first);
  fireEvent.click(await screen.findByText('إلغاء الجلسة'));
  await screen.findByText('أُلغيت جلسة الجهاز.');
  expect(state.post.mock.calls.map(call => call[1].action)).toEqual([
    'availability', 'revoke', 'availability', 'availability', 'revoke',
  ]);
});

it('closes a late grant even after leaving the device page', async () => {
  state.enabled = true;
  let resolve!: (value: ReturnType<typeof active>) => void;
  state.post.mockResolvedValueOnce({ data: { available: true } })
    .mockImplementationOnce(() => new Promise(done => { resolve = done; }))
    .mockResolvedValueOnce({ data: { status: 'closed' } });
  const view = render(<DeviceLeaseControl fieldId="f" deviceId="d" />);
  const button = await screen.findByText('تزويد الجهاز بجلسة مؤقتة');
  fireEvent.click(screen.getByLabelText(/ربط هذا الجهاز/));
  fireEvent.click(screen.getByLabelText(/معالجة الصوت/));
  fireEvent.click(button);
  view.unmount();
  resolve(active());
  await waitFor(() => expect(state.post).toHaveBeenCalledTimes(3));
  expect(state.post.mock.calls[2][1]).toEqual({
    action: 'revoke', field_id: 'f', device_id: 'd', session_id: 'b'.repeat(32),
  });
});
