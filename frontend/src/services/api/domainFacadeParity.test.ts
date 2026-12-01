import { describe, it, expect } from 'vitest';
import * as apiFacade from '../api';
import * as productivityZones from './productivityZones';
import { GIS_CLOUD_NATIVE_CAPABILITY_ID } from './gisCloudNative';

describe('services/api.ts compatibility facade — extracted domain module parity', () => {
  it('re-exports every productivityZones runtime function identically', () => {
    for (const [name, fn] of Object.entries(productivityZones)) {
      expect((apiFacade as Record<string, unknown>)[name]).toBe(fn);
    }
  });

  it('re-exports the GIS capability owner', () => {
    expect(apiFacade.GIS_CLOUD_NATIVE_CAPABILITY_ID).toBe(GIS_CLOUD_NATIVE_CAPABILITY_ID);
  });
});
