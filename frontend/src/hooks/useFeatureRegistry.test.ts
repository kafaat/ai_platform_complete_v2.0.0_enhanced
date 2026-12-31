// FAILURE_RETRY_TTL_MS (30 s) في useFeatureRegistry: فشل السجلّ يُخزَّن «غير متاح» مؤقّتاً
// كي لا يُطرَق الخادم مع كلّ تركيب، ثمّ ينتهي فيُعاد الجلب ويتعافى الغلاف.
// الساعة مُزيَّفة (Date فقط) كي يبقى waitFor/الوعود على المؤقّتات الحقيقيّة.
import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { resetFeatureRegistryCache, useFeatureRegistry } from './useFeatureRegistry';

const T0 = new Date('2026-11-29T12:00:00Z');
const TTL_MS = 30_000;

const okResponse = {
  data: {
    features: [{ backend_flag: 'FEATURE_GIS_CLOUD_NATIVE', enabled: false, page: 'gis-cloud-native' }],
  },
};

describe('useFeatureRegistry — failure retry TTL', () => {
  beforeEach(() => {
    resetFeatureRegistryCache();
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(T0);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    resetFeatureRegistryCache();
  });

  it('recovers all mounted consumers at the shared TTL and stops retrying on success', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0);
    const get = vi.spyOn(kongApi, 'get')
      .mockRejectedValueOnce(new Error('registry down'))
      .mockRejectedValueOnce(new Error('still down'))
      .mockResolvedValue(okResponse as never);
    const shell = renderHook(() => useFeatureRegistry());
    const advance = async (ms: number) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    };
    await advance(TTL_MS - 1);
    expect(shell.result.current.unavailable).toBe(true);
    const nav = renderHook(() => useFeatureRegistry());
    expect(nav.result.current.unavailable).toBe(true);
    expect(get).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(get).toHaveBeenCalledTimes(2);
    expect(shell.result.current.unavailable).toBe(true);
    await advance(TTL_MS);
    expect(get).toHaveBeenCalledTimes(3);
    for (const hook of [shell, nav]) {
      expect(hook.result.current.unavailable).toBe(false);
      expect(hook.result.current.pages['gis-cloud-native']).toBe(false);
    }
    await advance(3 * TTL_MS);
    expect(get).toHaveBeenCalledTimes(3);
  });

  it('cancels a pending retry after the last consumer unmounts', async () => {
    vi.useFakeTimers();
    const get = vi.spyOn(kongApi, 'get').mockRejectedValue(new Error('registry down'));
    const shell = renderHook(() => useFeatureRegistry());
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(shell.result.current.unavailable).toBe(true);
    shell.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(TTL_MS); });
    expect(get).toHaveBeenCalledTimes(1);
  });

  it('serves the cached unavailable state within the TTL, then refetches and recovers after it', async () => {
    const get = vi
      .spyOn(kongApi, 'get')
      .mockRejectedValueOnce(new Error('registry down'))
      .mockResolvedValue(okResponse as never);

    // ١) الفشل الأوّل: يُخزَّن unavailable (fail-open).
    const first = renderHook(() => useFeatureRegistry());
    await waitFor(() => expect(first.result.current.unavailable).toBe(true));
    expect(first.result.current.loaded).toBe(true);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith('/api/v1/features');
    first.unmount();

    // ٢) داخل الـTTL (قبل حدّه بمللي ثانية): لا جلب جديد، والحالة المخزّنة تُقدَّم فوراً.
    vi.setSystemTime(T0.getTime() + TTL_MS - 1);
    const withinTtl = renderHook(() => useFeatureRegistry());
    expect(withinTtl.result.current.unavailable).toBe(true);
    await waitFor(() => expect(withinTtl.result.current.loaded).toBe(true));
    expect(withinTtl.result.current.unavailable).toBe(true);
    expect(get).toHaveBeenCalledTimes(1);
    withinTtl.unmount();

    // ٣) عند انقضاء الـTTL: يُعاد الجلب ويتعافى السجلّ.
    vi.setSystemTime(T0.getTime() + TTL_MS);
    const afterTtl = renderHook(() => useFeatureRegistry());
    await waitFor(() => expect(afterTtl.result.current.unavailable).toBe(false));
    expect(get).toHaveBeenCalledTimes(2);
    expect(afterTtl.result.current.loaded).toBe(true);
    expect(afterTtl.result.current.flags).toEqual({ FEATURE_GIS_CLOUD_NATIVE: false });
    expect(afterTtl.result.current.pages).toEqual({ 'gis-cloud-native': false });
    afterTtl.unmount();

    // ٤) النجاح لا ينتهي: لا جلب إضافيّ ولو بعد زمن طويل.
    vi.setSystemTime(T0.getTime() + 10 * TTL_MS);
    const later = renderHook(() => useFeatureRegistry());
    expect(later.result.current.unavailable).toBe(false);
    expect(later.result.current.loaded).toBe(true);
    await waitFor(() => expect(later.result.current.flags).toEqual({ FEATURE_GIS_CLOUD_NATIVE: false }));
    expect(get).toHaveBeenCalledTimes(2);
  });
});
