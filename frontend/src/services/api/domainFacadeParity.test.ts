import { describe, it, expect } from 'vitest';
import * as apiFacade from '../api';
import * as productivityZones from './productivityZones';
import * as gisCloudNative from './gisCloudNative';

describe('services/api.ts compatibility facade — extracted domain module parity', () => {
  it('re-exports every productivityZones runtime function identically', () => {
    for (const [name, fn] of Object.entries(productivityZones)) {
      expect((apiFacade as Record<string, unknown>)[name]).toBe(fn);
    }
  });

  it('re-exports every gisCloudNative runtime function identically', () => {
    for (const [name, fn] of Object.entries(gisCloudNative)) {
      expect((apiFacade as Record<string, unknown>)[name]).toBe(fn);
    }
  });
});
