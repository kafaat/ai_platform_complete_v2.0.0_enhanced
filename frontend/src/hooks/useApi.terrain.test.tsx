import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const who = vi.hoisted(() => ({ now: ['t1', 'u1', 1] as readonly unknown[] | null }));
vi.mock('./useAuth', async (original) => ({
  ...(await original<typeof import('./useAuth')>()),
  useAuthSessionQueryIdentity: () => who.now,
}));

import { kongApi } from '../services/api';
import { useFieldTerrain } from './useApi';

const SURFACE = { rows_m: [[1, 2], [3, 4]], dx_m: 30, dy_m: 30 };
const envelope = (id: string) => ({
  terrain_preview: { field_id: id, surface: SURFACE, source: { vertical_datum: 'EGM2008' } },
  dem_auto_fill: { computed: { field_id: id, computed: true, elevation_m: { min: 1, max: 4, mean: 2.5 } } },
});
const get = vi.spyOn(kongApi, 'get');
let client: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) =>
  <QueryClientProvider client={client}>{children}</QueryClientProvider>;

beforeEach(() => {
  client = new QueryClient();
  who.now = ['t1', 'u1', 1];
  get.mockReset();
});
afterEach(cleanup);

describe('useFieldTerrain', () => {
  it('asks for the surface and reads it with the numbers of the same field', async () => {
    get.mockResolvedValue({ data: envelope('f1') });
    const { result } = renderHook(() => useFieldTerrain('f1'), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(get).toHaveBeenCalledWith('/api/v1/fields/f1/terrain', { params: { include_surface: true } });
    expect(result.current.data).toMatchObject({
      computed: true, surface: SURFACE, terrainSource: { vertical_datum: 'EGM2008' }, elevation_m: { mean: 2.5 },
    });
  });

  it('shows neither the surface nor the numbers of another field', async () => {
    get.mockResolvedValue({ data: envelope('other') });
    const { result } = renderHook(() => useFieldTerrain('f1'), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ computed: false, surface: undefined, terrainSource: undefined });
  });

  it('gives the next person nothing the one before was shown, and asks nobody unknown', async () => {
    get.mockResolvedValueOnce({ data: envelope('f1') }).mockReturnValue(new Promise(() => {}));
    const { result, rerender } = renderHook(() => useFieldTerrain('f1'), { wrapper });
    await waitFor(() => expect(result.current.data?.surface).toEqual(SURFACE));
    who.now = ['t1', 'u2', 2];
    rerender();
    expect(result.current.data).toBeUndefined();
    expect(get).toHaveBeenCalledTimes(2);
    who.now = null;
    rerender();
    expect(result.current.data).toBeUndefined();
    expect(get).toHaveBeenCalledTimes(2);
  });
});
