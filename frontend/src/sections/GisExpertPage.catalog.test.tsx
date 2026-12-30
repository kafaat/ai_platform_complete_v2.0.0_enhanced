import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { can, canAccess } from '../lib/permissions';
import { kongApi } from '../services/api';
import GisExpertPage from './GisExpertPage';

afterEach(() => {
  cleanup();
  useAuthStore.setState(useAuthStore.getInitialState());
  vi.restoreAllMocks();
});

it('renders the STAC catalog data from the read-only GIS client paths', async () => {
  const post = vi.spyOn(kongApi, 'post');
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async path => {
    switch (path) {
      case '/api/v1/gis/cloud-native/stac':
        return { data: { id: 'sahool-catalog', title: 'Season imagery catalog', stac_version: '1.0.0', conformsTo: [] } };
      case '/api/v1/gis/cloud-native/stac/collections':
        return { data: { collections: [{ id: 'season-imagery', title: 'Field scenes' }] } };
      case '/api/v1/gis/cloud-native/stac/search':
        return { data: { numberMatched: 1, features: [{ id: 'scene-1', properties: { 'eo:cloud_cover': 10 } }] } };
      case '/api/v1/gis/cloud-native/ogc/conformance':
        return { data: { conformsTo: [] } };
      default:
        return { data: { collections: [] } };
    }
  });

  render(<QueryClientProvider client={new QueryClient()}><GisExpertPage /></QueryClientProvider>);
  expect(await screen.findByText(/Season imagery catalog/)).toBeInTheDocument();
  expect(await screen.findByText('Field scenes')).toBeInTheDocument();
  expect(await screen.findByText(/scene-1/)).toBeInTheDocument();
  expect(get).toHaveBeenCalledWith('/api/v1/gis/cloud-native/stac/search', {
    params: { limit: 50 },
    signal: expect.any(AbortSignal),
  });
  expect(post).not.toHaveBeenCalled();
});

it.each(['worker', 'viewer', 'agronomist'])(
  'recovers the read-only catalog for %s without editing sessions, locks or COG writes', async role => {
    expect(canAccess(role, 'gis-expert')).toBe(true);
    expect(can(role, 'edit', 'field')).toBe(false);
    const tenantId = 'catalog-read-only';
    const user = { tenant_id: tenantId, role, email: 'reader@example.test' };
    useAuthStore.setState({ isAuthenticated: true, tenantId, user, token: 'test-session' });
    const post = vi.spyOn(kongApi, 'post').mockRejectedValue(new Error('Unexpected POST'));
    const remove = vi.spyOn(kongApi, 'delete').mockRejectedValue(new Error('Unexpected DELETE'));
    const get = vi.spyOn(kongApi, 'get').mockImplementation(async path => {
      if (path.endsWith('/stac')) {
        return { data: { id: 'catalog', title: 'Recovered catalog', stac_version: '1.0.0', conformsTo: [] } };
      }
      if (path.endsWith('/search')) return { data: { numberMatched: 0, features: [] } };
      return { data: { collections: [], conformsTo: [] } };
    });
    get.mockRejectedValueOnce({ response: { status: 503 } });
    const client = new QueryClient();
    render(<QueryClientProvider client={client}><GisExpertPage /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole('button', { name: /إعادة المحاولة/ }));
    expect(await screen.findByText(/Recovered catalog/)).toBeInTheDocument();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const reads = get.mock.calls.map(([path]) => path);
    for (const path of ['stac', 'stac/collections', 'stac/search', 'ogc/conformance', 'ogc/collections', 'tile-cache-plan']) {
      expect(reads.filter(p => p === `/api/v1/gis/cloud-native/${path}`)).toHaveLength(2);
    }
    expect(post).not.toHaveBeenCalled();
    expect(remove).not.toHaveBeenCalled();
  },
);
