import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

function visit(role = 'owner') {
  useAuthStore.setState({ user: { role, tenant_id: 'fields-paging-test', email: 'o@example.test' } } as never);
  const get = serve();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter><MyFieldsPage /></MemoryRouter>
    </QueryClientProvider>,
  );
  return get;
}

it.each([
  ['manager', true], ['agronomist', false], ['worker', false], ['viewer', false],
] as const)('uses FIELD_CREATE for the %s new field shortcut', async (role, allowed) => {
  visit(role);
  await screen.findAllByText('حقل 001');
  expect(Boolean(screen.queryByText('حقل جديد'))).toBe(allowed);
});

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
  fireEvent.click(screen.getByText('تحميل المزيد', { selector: 'button' }));
  await screen.findAllByText('حقل 051');
  expect(get).toHaveBeenCalledTimes(2);
  expect(get.mock.calls[1][1]).toMatchObject({ params: { limit: 50, offset: 50 } });
  expect(screen.getByTestId('fields-page-progress')).toHaveTextContent('معروض 100 من 120 حقل');
});

it('finds a field beyond the loaded pages through the server search', async () => {
  const get = visit();
  await screen.findAllByText('حقل 001');
  // Exercise the debounce boundary independently of rendering a full page in jsdom.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    fireEvent.change(screen.getByPlaceholderText(/ابحث باسم الحقل/), { target: { value: 'zz-last' } });
    act(() => { vi.advanceTimersByTime(299); });
    expect(get).toHaveBeenCalledTimes(1);
    act(() => { vi.advanceTimersByTime(1); });
  } finally {
    vi.useRealTimers();
  }
  await screen.findAllByText('حقل 120');
  await waitFor(() => expect(screen.queryByText('حقل 001')).not.toBeInTheDocument());
  const last = get.mock.calls[get.mock.calls.length - 1][1];
  expect(last).toMatchObject({ params: { q: 'zz-last', offset: 0 } });
  expect(screen.getByTestId('fields-page-progress')).toHaveTextContent('معروض 1 من 1 حقل');
  // Totals stay those of the tenant while a search is applied.
  expect(screen.getByText('777.5 هـ')).toBeInTheDocument();
});

it('keeps the search box mounted and focused while an uncached search loads', async () => {
  // Review R-P05: a new search has no cached page, and the full-page loading state replaced
  // the whole screen, unmounting the input the user was typing in.
  useAuthStore.setState({ user: { role: 'owner', tenant_id: 'fields-search-focus', email: 'o@example.test' } } as never);
  let release: () => void = () => {};
  const held = new Promise<void>(resolve => { release = resolve; });
  vi.spyOn(kongApi, 'get').mockImplementation(async (_path, config) => {
    const params = (config as { params: Record<string, string | number | boolean> }).params;
    const q = String(params.q ?? '').toLowerCase();
    if (q) await held;
    const matching = q ? ALL.filter(f => f.field_code.toLowerCase().includes(q)) : ALL;
    return { data: { items: matching.slice(0, 50), total: matching.length, limit: 50, next_cursor: null, totals: TOTALS } };
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter><MyFieldsPage /></MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findAllByText('حقل 001');
  const input = screen.getByPlaceholderText(/ابحث باسم الحقل/) as HTMLInputElement;
  input.focus();
  fireEvent.change(input, { target: { value: 'zz-last' } });

  await screen.findByText('جارٍ البحث…');
  expect(screen.getByPlaceholderText(/ابحث باسم الحقل/)).toBe(input);
  expect(document.activeElement).toBe(input);
  expect(input.value).toBe('zz-last');
  expect(screen.getByText('777.5 هـ')).toBeInTheDocument();

  release();
  await screen.findAllByText('حقل 120');
  expect(screen.getByPlaceholderText(/ابحث باسم الحقل/)).toBe(input);
});
