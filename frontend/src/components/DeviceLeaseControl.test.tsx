import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import DeviceLeaseControl from './DeviceLeaseControl';

const state = vi.hoisted(() => ({ user: 'one', enabled: false, post: vi.fn() }));
vi.mock('../services/api/client', () => ({ kongApi: { post: state.post } }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['tenant', state.user] }));
vi.mock('../hooks/useFieldIntegrations', () => ({
  useFieldIntegrations: () => ({ data: { links: { leases: state.enabled } } }),
}));
afterEach(cleanup);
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
});
