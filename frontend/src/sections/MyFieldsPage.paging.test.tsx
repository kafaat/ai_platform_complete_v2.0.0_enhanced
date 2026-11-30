import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api';
import MyFieldsPage from './MyFieldsPage';

afterEach(() => vi.restoreAllMocks());

const ALL = Array.from({ length: 120 }, (_, i) => ({
  field_id: `field-${String(i + 1).padStart(3, '0')}`,
  name_ar: `حقل ${String(i + 1).padStart(3, '0')}`,
  // Only the last field (beyond the first two pages) carries this code.
  field_code: i === 119 ? 'ZZ-LAST' : `C-${i + 1}`,
  crop: 'wheat',
  area_ha: 2,
}));
// Whole-tenant totals: deliberately not derivable from any loaded page.
const TOTALS = { field_count: 120, area_ha: 777.5, crop_count: 4, ready_count: 9 };

function serve() {
  return vi.spyOn(kongApi, 'get').mockImplementation(async (_path, config) => {
    const params = (config as { params: Record<string, string | number | boolean> }).params;
    const limit = Number(params.limit);
    const offset = Number(params.offset);
    const q = String(params.q ?? '').toLowerCase();
    const matching = q ? ALL.filter(f => f.field_code.toLowerCase().includes(q)) : ALL;
    return {
      data: {
        items: matching.slice(offset, offset + limit),
        total: matching.length,
        limit,
        next_cursor: offset + limit < matching.length ? String(offset + limit) : null,
        totals: TOTALS,
      },
    };
  });
}

function visit() {
  useAuthStore.setState({ user: { role: 'owner', tenant_id: 'fields-paging-test', email: 'o@example.test' } } as never);
  const get = serve();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter><MyFieldsPage /></MemoryRouter>
    </QueryClientProvider>,
  );
  return get;
}

it('requests one bounded page without polygons and shows server totals, not page sums', async () => {
  const get = visit();
  await screen.findAllByText('حقل 001');
  expect(get).toHaveBeenCalledTimes(1);
  expect(get.mock.calls[0][1]).toMatchObject({ params: { limit: 50, offset: 0, include_geometry: false } });
  expect(screen.queryByText('حقل 051')).not.toBeInTheDocument();
  expect(screen.getByTestId('fields-page-progress')).toHaveTextContent('معروض 50 من 120 حقل');
  // 50 rows of 2 ha are loaded (100 ha); the page shows the tenant totals instead.
  expect(screen.getByText('777.5 هـ')).toBeInTheDocument();
  expect(screen.getByText('120')).toBeInTheDocument();
  expect(screen.getByText('جاهز: 9')).toBeInTheDocument();
});

it('fetches the next page only when asked', async () => {
  const get = visit();
  await screen.findAllByText('حقل 001');
  fireEvent.click(screen.getByRole('button', { name: 'تحميل المزيد' }));
  await screen.findAllByText('حقل 051');
  expect(get).toHaveBeenCalledTimes(2);
  expect(get.mock.calls[1][1]).toMatchObject({ params: { limit: 50, offset: 50 } });
  expect(screen.getByTestId('fields-page-progress')).toHaveTextContent('معروض 100 من 120 حقل');
});

it('finds a field beyond the loaded pages through the server search', async () => {
  const get = visit();
  await screen.findAllByText('حقل 001');
  fireEvent.change(screen.getByPlaceholderText(/ابحث باسم الحقل/), { target: { value: 'zz-last' } });
  await screen.findAllByText('حقل 120');
  await waitFor(() => expect(screen.queryByText('حقل 001')).not.toBeInTheDocument());
  const last = get.mock.calls[get.mock.calls.length - 1][1];
  expect(last).toMatchObject({ params: { q: 'zz-last', offset: 0 } });
  expect(screen.getByTestId('fields-page-progress')).toHaveTextContent('معروض 1 من 1 حقل');
  // Totals stay those of the tenant while a search is applied.
  expect(screen.getByText('777.5 هـ')).toBeInTheDocument();
});
