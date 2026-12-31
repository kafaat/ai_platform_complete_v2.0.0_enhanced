import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SessionHealth from './SessionHealth';

const io = vi.hoisted(() => ({ identity: vi.fn(), profile: vi.fn(), token: vi.fn(), scope: vi.fn() }));
vi.mock('../services/api/client', () => ({ authApi: { get: io.identity }, kongApi: { get: io.profile } }));
vi.mock('../hooks/useAuth', () => ({
  useAuthStore: () => ({
    user: { id: 8, role: 'owner' },
    token: 'captured',
    tenantId: 't',
    isAuthenticated: true,
  }),
}));
vi.mock('../lib/authStorage', () => ({ getAccessToken: io.token, getAuthScope: io.scope }));
const channels: Channel[] = [];
class Channel {
  constructor(public url: string) {
    channels.push(this);
  }
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  send = vi.fn();
  close = vi.fn();
  frame(type: string, tenant_id = 't') {
    this.onmessage?.({
      data: JSON.stringify({ type, tenant_id, channel: 'sahool.notifications.' + tenant_id }),
    });
  }
}
beforeEach(() => {
  channels.length = 0;
  vi.stubGlobal('WebSocket', Channel);
  io.scope.mockReturnValue('scope');
  io.token.mockReturnValue('captured');
  io.identity.mockResolvedValue({ data: { sub: '8', tenant_id: 't', role: 'owner' } });
  io.profile.mockResolvedValue({ data: { user: { user_id: 8, tenant_id: 't', role: 'admin' } } });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});
function verify() {
  const view = render(<SessionHealth />);
  fireEvent.click(screen.getByRole('button'));
  return view;
}
async function connect() {
  const view = verify();
  await waitFor(() => expect(channels[0]?.onopen).toBeTypeOf('function'));
  channels[0].onopen?.();
  channels[0].frame('auth_ok');
  return view;
}
it('only verifies an acknowledged tenant subscription with a heartbeat', async () => {
  await connect();
  expect(channels[0].url).toMatch(/^wss?:\/\/[^/]+\/api\/v1\/notifications\/ws$/);
  expect(JSON.parse(channels[0].send.mock.calls[0][0])).toEqual({ type: 'auth', token: 'captured' });
  channels[0].frame('subscribed');
  expect(JSON.parse(channels[0].send.mock.calls[1][0])).toEqual({ type: 'ping' });
  channels[0].frame('pong');
  await screen.findByText(/أجابت عن نبضة/);
  expect(channels[0].close).toHaveBeenCalledOnce();
});
it.each(['viewer', 'unknown'])('rejects conflicting platform role %s', async (role) => {
  io.profile.mockResolvedValue({ data: { user: { user_id: 8, tenant_id: 't', role } } });
  verify();
  await screen.findByText(/تعذّر تأكيد تطابق/);
});
it('rejects a subscription for another tenant', async () => {
  await connect();
  channels[0].frame('subscribed', 'foreign');
  await screen.findByText(/تعذّر التحقق من قناة/);
  expect(channels[0].send).toHaveBeenCalledTimes(1);
});
it('closes as soon as the settings page leaves', async () => {
  const view = await connect();
  view.unmount();
  expect(channels[0].close).toHaveBeenCalledOnce();
});
it('will not send a heartbeat after a scope change', async () => {
  await connect();
  io.scope.mockReturnValue('other');
  channels[0].frame('subscribed');
  await screen.findByText(/تحقق من توافق/);
  expect(channels[0].send).toHaveBeenCalledTimes(1);
});
