import { cleanup, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import GisExpertPage from './GisExpertPage';

afterEach(() => {
  cleanup();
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
