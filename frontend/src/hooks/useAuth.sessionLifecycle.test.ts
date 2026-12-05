import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getCurrentUser, login, logout } from '../services/api';
import { useAuthStore } from './useAuth';

vi.mock('../services/api', () => ({
  login: vi.fn(),
  logout: vi.fn().mockResolvedValue({ status: 'ok' }),
  register: vi.fn(),
  acceptInvitation: vi.fn(),
  getCurrentUser: vi.fn(),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const alice = { id: 1, email: 'alice@example.test', full_name: 'Alice', role: 'farmer', tenant_id: 'tenant-a' };
const bob = { id: 2, email: 'bob@example.test', full_name: 'Bob', role: 'viewer', tenant_id: 'tenant-b' };

async function signIn(user = alice, token = `token-${user.id}`) {
  vi.mocked(login).mockResolvedValueOnce({ access_token: token, refresh_token: null, user });
  await useAuthStore.getState().login(user.email, 'test-password');
}

function snapshot() {
  const state = useAuthStore.getState();
  return {
    token: state.token, tenantId: state.tenantId, user: state.user,
    authenticated: state.isAuthenticated, demo: state.isDemoMode,
    storage: {
      token: sessionStorage.getItem('sahool_access_token'),
      tenant: sessionStorage.getItem('sahool_tenant_id'),
      user: sessionStorage.getItem('sahool_user'),
      persisted: sessionStorage.getItem('sahool-auth'),
    },
  };
}

function pendingRefresh() {
  const reply = deferred<Awaited<ReturnType<typeof getCurrentUser>>>();
  vi.mocked(getCurrentUser).mockReturnValueOnce(reply.promise);
  return { ...reply, done: useAuthStore.getState().refreshUser() };
}

describe('refreshUser session ownership at the storage boundary', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(logout).mockResolvedValue({ status: 'ok' });
    useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false });
    sessionStorage.clear();
    localStorage.clear();
  });

  it('a late reply cannot repopulate identity after logout', async () => {
    await signIn();
    const refresh = pendingRefresh();
    await useAuthStore.getState().logout();
    const signedOut = snapshot();
    refresh.resolve({ user_id: alice.id, email: alice.email, role: 'owner', tenant_id: alice.tenant_id });
    await refresh.done;
    expect(snapshot()).toEqual(signedOut);
  });

  it('a late partial reply cannot replace B or borrow B fallback fields', async () => {
    await signIn();
    const refresh = pendingRefresh();
    await useAuthStore.getState().logout();
    await signIn(bob);
    const signedInB = snapshot();
    refresh.resolve({ user_id: alice.id, role: 'owner' });
    await refresh.done;
    expect(snapshot()).toEqual(signedInB);
  });

  it('logout and login to the same account with the same token still ends old work', async () => {
    await signIn();
    const refresh = pendingRefresh();
    await useAuthStore.getState().logout();
    await signIn();
    const nextSession = snapshot();
    refresh.resolve({ user_id: alice.id, role: 'owner' });
    await refresh.done;
    expect(snapshot()).toEqual(nextSession);
  });

  it('a tenant switch and return cannot revive a request from before the switch', async () => {
    await signIn();
    const refresh = pendingRefresh();
    useAuthStore.getState().setTenant('tenant-b');
    useAuthStore.getState().setTenant('tenant-a');
    const returnedSession = snapshot();
    refresh.resolve({ user_id: alice.id, role: 'owner' });
    await refresh.done;
    expect(snapshot()).toEqual(returnedSession);
  });

  it('an account replacement without a token change still invalidates old work', async () => {
    await signIn();
    const refresh = pendingRefresh();
    useAuthStore.setState({ user: { ...bob, tenant_id: alice.tenant_id } });
    const replaced = snapshot();
    refresh.resolve({ user_id: alice.id, role: 'owner' });
    await refresh.done;
    expect(snapshot()).toEqual(replaced);
  });

  it('a current reply uses fallback fields captured when its request began', async () => {
    await signIn();
    const refresh = pendingRefresh();
    // A concurrent view update does not change the session identity.
    useAuthStore.setState({ user: { ...alice, full_name: 'A later view value' } });
    refresh.resolve({ role: 'owner' });
    await refresh.done;
    expect(useAuthStore.getState().user).toEqual({ ...alice, role: 'owner' });
    expect(JSON.parse(sessionStorage.getItem('sahool_user')!)).toEqual({ ...alice, role: 'owner' });
  });

  it('a valid tenant refresh keeps canonical and persisted storage consistent', async () => {
    await signIn();
    const refresh = pendingRefresh();
    refresh.resolve({ tenant_id: 'tenant-authoritative', role: 'owner' });
    await refresh.done;
    expect(useAuthStore.getState().tenantId).toBe('tenant-authoritative');
    expect(useAuthStore.getState().user?.tenant_id).toBe('tenant-authoritative');
    expect(sessionStorage.getItem('sahool_tenant_id')).toBe('tenant-authoritative');
    expect(JSON.parse(sessionStorage.getItem('sahool-auth')!).state.tenantId).toBe('tenant-authoritative');
  });

  it('a late rejected request cannot change the new session', async () => {
    await signIn();
    const refresh = pendingRefresh();
    const rejected = expect(refresh.done).rejects.toThrow('expired');
    await useAuthStore.getState().logout();
    await signIn(bob);
    const signedInB = snapshot();
    refresh.reject(new Error('expired'));
    await rejected;
    expect(snapshot()).toEqual(signedInB);
  });

  it('does not request a profile when logged out or in demo mode', async () => {
    await useAuthStore.getState().refreshUser();
    useAuthStore.getState().loginDemo();
    const demo = snapshot();
    await useAuthStore.getState().refreshUser();
    expect(getCurrentUser).not.toHaveBeenCalled();
    expect(snapshot()).toEqual(demo);
  });
});
