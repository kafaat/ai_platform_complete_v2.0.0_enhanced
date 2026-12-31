// Runtime feature registry hook — aligns frontend navigation with backend FEATURE_* flags.
// Fail-open while the registry is loading/unavailable so direct pages can still show
// their own degraded/feature-disabled states instead of breaking the shell.
import { useEffect, useMemo, useState } from 'react';
import type { PageId } from '../App';
import { advancedFeatureForPage } from '../lib/featureFlags';
import { getFeatureRegistry, type FeatureRegistryResponse } from '../services/api';

export interface RuntimeFeatureRegistryState {
  loaded: boolean;
  loading: boolean;
  unavailable: boolean;
  flags: Record<string, boolean>;
  pages: Record<string, boolean>;
}

const EMPTY: RuntimeFeatureRegistryState = {
  loaded: false,
  loading: false,
  unavailable: false,
  flags: {},
  pages: {},
};

const FAILURE_RETRY_TTL_MS = 30_000;

let cached: RuntimeFeatureRegistryState | null = null;
let cachedAt = 0;
let inFlight: Promise<RuntimeFeatureRegistryState> | null = null;

export function resetFeatureRegistryCache(): void {
  cached = null;
  cachedAt = 0;
  inFlight = null;
}

function normalize(data: FeatureRegistryResponse): RuntimeFeatureRegistryState {
  const flags: Record<string, boolean> = {};
  const pages: Record<string, boolean> = {};
  for (const item of data.features ?? []) {
    if (!item.backend_flag) continue;
    flags[item.backend_flag] = Boolean(item.enabled);
    if (item.page) pages[item.page] = Boolean(item.enabled);
  }
  return { loaded: true, loading: false, unavailable: false, flags, pages };
}

function loadRegistry(now: number = Date.now()): Promise<RuntimeFeatureRegistryState> {
  if (cached && (!cached.unavailable || now - cachedAt < FAILURE_RETRY_TTL_MS)) {
    return Promise.resolve(cached);
  }
  if (inFlight) return inFlight;
  inFlight = getFeatureRegistry()
    .then((data) => {
      cached = normalize(data);
      cachedAt = Date.now();
      return cached;
    })
    .catch(() => {
      // Registry itself should not become a single point of failure for the UI shell,
      // but failures expire after FAILURE_RETRY_TTL_MS so mounted consumers can recover.
      cached = { ...EMPTY, loaded: true, unavailable: true };
      cachedAt = Date.now();
      return cached;
    })
    .finally(() => { inFlight = null; });
  return inFlight;
}

export function useFeatureRegistry(): RuntimeFeatureRegistryState {
  const [state, setState] = useState<RuntimeFeatureRegistryState>(cached ?? { ...EMPTY, loading: true });

  useEffect(() => {
    let mounted = true;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const refresh = async () => {
      const next = await loadRegistry();
      if (!mounted) return;
      setState(next);
      if (next.unavailable) {
        // The shell and navigation may mount at different times. Reuse the same
        // failure deadline and in-flight request, then stop on the first success.
        const elapsed = Math.max(0, Date.now() - cachedAt);
        retry = setTimeout(refresh, Math.max(0, FAILURE_RETRY_TTL_MS - elapsed));
      }
    };
    void refresh();
    return () => {
      mounted = false;
      clearTimeout(retry);
    };
  }, []);

  return useMemo(() => state, [state]);
}

export function isRuntimePageEnabled(page: PageId, registry: RuntimeFeatureRegistryState): boolean {
  const feature = advancedFeatureForPage(page);
  if (!feature) return true;
  if (!feature.envEnabled) return false;
  // While loading/unavailable, fail open: page components still handle 404 with FeatureDisabledState.
  if (!registry.loaded || registry.unavailable) return true;
  const byBackend = registry.flags[feature.backendFlag];
  if (byBackend === false) return false;
  const byPage = registry.pages[page];
  if (byPage === false) return false;
  return true;
}
