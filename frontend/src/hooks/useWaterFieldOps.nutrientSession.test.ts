import { renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useNutrient4rPlan } from './useWaterFieldOps';
import type { FourRPlanResponse, Soil4RInput } from '../lib/waterFieldOps';

const mocks = vi.hoisted(() => ({
  state: { tenantId: 'tenant-a', user: { id: 'user-a', role: 'farmer' }, token: 'token-a', isAuthenticated: true, isDemoMode: false },
  session: ['tenant-a', 'user-a', 'farmer', 1] as [string, string, string, number] | null,
  storageToken: 'token-a',
  scope: '["tenant-a","user-a"]',
  listeners: new Set<() => void>(),
  post: vi.fn(),
}));
vi.mock('./useAuth', () => ({
  useAuthSessionQueryIdentity: () => mocks.session,
  useAuthStore: Object.assign((selector: (s: typeof mocks.state) => unknown) => selector(mocks.state), {
    getState: () => mocks.state,
    subscribe: (listener: () => void) => {
      mocks.listeners.add(listener);
      return () => mocks.listeners.delete(listener);
    },
  }),
}));
vi.mock('../lib/authStorage', () => ({
  getAccessToken: () => mocks.storageToken,
  getAuthScope: () => mocks.scope,
}));
vi.mock('../services/api', () => ({ kongApi: { post: mocks.post } }));
vi.mock('@tanstack/react-query', () => ({
  useQuery: (options: unknown) => options,
  useMutation: vi.fn(),
}));

type CapturedQuery = {
  queryKey: unknown[];
  enabled: boolean;
  queryFn: (context: { signal: AbortSignal }) => Promise<FourRPlanResponse>;
};
const approved = { source: 'approved_soil_lab', field_id: 'north' } as const;
const manual: Soil4RInput = { fertilizer_scenario: {
  input_basis: 'synthetic', nutrient_basis: 'N', source_ref: 'fixture:wheat',
  target_yield_t_ha: 6, uptake_kg_per_t: 25, soil_supply_kg_ha: 30,
  fertilizer_grade_pct: 46, use_efficiency: 0.75,
} };
const capture = (input: Soil4RInput | null = null, fieldId: string | null = 'north') =>
  renderHook(() => useNutrient4rPlan(input, fieldId)).result.current as unknown as CapturedQuery;
const signal = () => new AbortController().signal;
function change(patch: Partial<typeof mocks.state>) {
  mocks.state = { ...mocks.state, ...patch };
  for (const listener of mocks.listeners) listener();
}
beforeEach(() => {
  mocks.state = { tenantId: 'tenant-a', user: { id: 'user-a', role: 'farmer' }, token: 'token-a', isAuthenticated: true, isDemoMode: false };
  mocks.session = ['tenant-a', 'user-a', 'farmer', 1];
  mocks.storageToken = 'token-a';
  mocks.scope = '["tenant-a","user-a"]';
  mocks.listeners.clear();
  mocks.post.mockReset().mockResolvedValue({ data: approved });
});

describe('4R approved sample and manual scenario session boundary', () => {
  it('uses the owner route, field, abort signal and authenticated scope', async () => {
    const q = capture(), s = signal();
    expect(q.enabled).toBe(true);
    await expect(q.queryFn({ signal: s })).resolves.toEqual(approved);
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/nutrients/4r-plan', null,
      { params: { field_id: 'north' }, signal: s, expectedAuthScope: mocks.scope });
    expect(mocks.listeners.size).toBe(0);
  });
  it('preserves manual planning without attributing it to a field', async () => {
    mocks.post.mockResolvedValue({ data: { plan: [] } });
    const q = capture(manual, null), s = signal();
    await expect(q.queryFn({ signal: s })).resolves.toEqual({ plan: [] });
    expect(mocks.post).toHaveBeenCalledWith('/api/v1/nutrients/4r-plan', manual,
      { signal: s, expectedAuthScope: mocks.scope });
  });
  it('rejects a wrong-field approved-sample response', async () => {
    mocks.post.mockResolvedValue({ data: { ...approved, field_id: 'south' } });
    await expect(capture().queryFn({ signal: signal() })).rejects.toThrow();
  });
  it('does not send an anonymous manual calculation even on refetch', async () => {
    mocks.session = null;
    change({ isAuthenticated: false });
    const q = capture(manual, null);
    expect(q.enabled).toBe(false);
    await expect(q.queryFn({ signal: signal() })).rejects.toThrow('session changed');
    expect(mocks.post).not.toHaveBeenCalled();
  });
  it('separates same-tenant accounts, roles and successive logins without exposing the bearer', () => {
    const initial = capture().queryKey;
    change({ token: 'token-b' });
    mocks.storageToken = 'token-b';
    mocks.session = ['tenant-a', 'user-a', 'farmer', 2];
    const login = capture().queryKey;
    expect(login).not.toEqual(initial);
    expect(JSON.stringify(login)).not.toContain('token-b');
    change({ user: { id: 'user-a', role: 'viewer' } });
    mocks.session = ['tenant-a', 'user-a', 'viewer', 2];
    const role = capture().queryKey;
    expect(role).not.toEqual(login);
    change({ user: { id: 'user-b', role: 'viewer' } });
    mocks.scope = '["tenant-a","user-b"]';
    mocks.session = ['tenant-a', 'user-b', 'viewer', 3];
    expect(capture().queryKey).not.toEqual(role);
  });
  it('blocks an obsolete callback and a storage mismatch before sending', async () => {
    const q = capture();
    change({ token: 'token-b' });
    mocks.storageToken = 'token-b';
    await expect(q.queryFn({ signal: signal() })).rejects.toThrow('session changed');
    mocks.storageToken = 'wrong';
    const mismatch = capture();
    expect(mismatch.enabled).toBe(false);
    await expect(mismatch.queryFn({ signal: signal() })).rejects.toThrow('session changed');
    expect(mocks.post).not.toHaveBeenCalled();
  });
  it('rejects cancellation and a revoked session even if the original tenant is restored', async () => {
    const controller = new AbortController();
    controller.abort();
    await expect(capture().queryFn({ signal: controller.signal })).rejects.toThrow('session changed');
    let resolve!: (value: { data: typeof approved }) => void;
    mocks.post.mockReturnValue(new Promise(r => { resolve = r; }));
    const pending = capture().queryFn({ signal: signal() });
    change({ tenantId: 'tenant-b' });
    change({ tenantId: 'tenant-a' });
    resolve({ data: approved });
    await expect(pending).rejects.toThrow('session changed');
    expect(mocks.listeners.size).toBe(0);
  });
  it('preserves a current 404 but does not cache a stale 404 as a disabled feature', async () => {
    mocks.post.mockRejectedValue({ response: { status: 404 } });
    await expect(capture().queryFn({ signal: signal() })).resolves.toEqual({ disabled: true });
    let reject!: (reason: unknown) => void;
    mocks.post.mockReturnValue(new Promise((_, r) => { reject = r; }));
    const pending = capture().queryFn({ signal: signal() });
    change({ token: 'token-b' });
    reject({ response: { status: 404 } });
    await expect(pending).rejects.toThrow('session changed');
    expect(mocks.listeners.size).toBe(0);
  });
});
