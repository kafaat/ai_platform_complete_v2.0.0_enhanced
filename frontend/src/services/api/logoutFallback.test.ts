import axios from 'axios';
import { afterEach, expect, it, vi } from 'vitest';
import { logout } from './auth';

const primary = vi.hoisted(() => vi.fn());
vi.mock('./client', () => ({
  MOCK_MODE: false,
  tryReal: (fn: () => unknown) => fn(),
  authApi: { post: primary },
  authEnrollmentApi: {},
  kongApi: {},
}));
afterEach(() => vi.restoreAllMocks());
it('revokes only the captured bearer and preserves the primary cookie failure', async () => {
  const fallback = vi.spyOn(axios, 'post').mockResolvedValue({ data: {} });
  const failure = new Error('cookie revocation failed');
  primary.mockRejectedValue(failure);
  await expect(logout('old-session')).rejects.toBe(failure);
  expect(fallback).toHaveBeenCalledWith(
    '/api/v1/auth/logout',
    {},
    expect.objectContaining({ headers: { Authorization: 'Bearer old-session' } }),
  );
});
it('does not fall back without a captured token or after success', async () => {
  const fallback = vi.spyOn(axios, 'post').mockResolvedValue({ data: {} });
  primary.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce({ data: { status: 'ok' } });
  await expect(logout()).rejects.toThrow('offline');
  await logout('old-session');
  expect(fallback).not.toHaveBeenCalled();
});
