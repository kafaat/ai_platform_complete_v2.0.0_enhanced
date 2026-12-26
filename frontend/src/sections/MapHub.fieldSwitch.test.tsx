import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { FIELDS } from '../../e2e/fixtures/fields';
import { STORAGE_KEYS } from '../lib/authStorage';
import { useAuthStore } from '../hooks/useAuth';
import { indicatorsApi, kongApi, rasterApi, soilApi, vegetationApi, weatherApi } from '../services/api';
import { toastStore } from '../services/websocket';
import MapHub from './MapHub';

// Tile rendering requires a browser; the screen's own state, effects and requests are real.
vi.mock('../components/maphub/HubMap', () => ({ default: () => null }));

const [A, B] = FIELDS;
const DATES: Record<string, string[]> = {
  [A.field_id]: ['2026-06-20', '2026-06-10'],
  [B.field_id]: ['2026-05-20', '2026-05-10'],
};
type Answer = { resolve: (data: unknown) => void; reject: (cause: Error) => void };
let backfills: Record<string, Answer>;
let datesHeld: Record<string, () => void> | null;
let runStatus: string;

const pathOf = (fieldId: string, tail: string) => `/api/v1/fields/${fieldId}/${tail}`;
const shownDates = () => screen.queryAllByTestId('imagery-timeline-items')
  .flatMap(list => [...list.querySelectorAll('[data-date]')].map(item => item.getAttribute('data-date')));
const prepare = () => screen.getByTestId('two-year-imagery-backfill').querySelector('button')!;
const choose = (fieldId: string) => fireEvent.change(
  screen.getByRole('option', { name: A.name_ar }).closest('select')!, { target: { value: fieldId } });
const settle = () => act(async () => { await new Promise(done => setTimeout(done, 0)); });

beforeEach(() => {
  backfills = {};
  datesHeld = null;
  runStatus = 'running';
  const user = { role: 'owner', tenant_id: 'map-switch', email: 'map-user@example.test' };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, 'map-switch');
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'session');
  useAuthStore.setState({ user, tenantId: 'map-switch', token: 'session', isAuthenticated: true });
  vi.spyOn(kongApi, 'get').mockImplementation(async path => {
    if (path === '/api/v1/fields') return { data: FIELDS };
    for (const [id, days] of Object.entries(DATES)) {
      if (path === pathOf(id, 'available-dates')) {
        if (datesHeld) await new Promise<void>(go => { datesHeld![id] = go; });
        return { data: { dates: days.map(date => ({ date, has_cog: false, scene_id: `scene-${id}-${date}` })) } };
      }
      if (path === pathOf(id, 'imagery/backfill/7')) return { data: { status: runStatus } };
    }
    return { data: {} };
  });
  vi.spyOn(kongApi, 'post').mockImplementation(path => {
    const id = Object.keys(DATES).find(fieldId => path === pathOf(fieldId, 'imagery/backfill'));
    if (!id) return Promise.resolve({ data: {} });
    return new Promise((resolve, reject) => {
      backfills[id] = { resolve: data => resolve({ data }), reject };
    });
  });
  for (const client of [indicatorsApi, rasterApi, soilApi, vegetationApi, weatherApi]) {
    vi.spyOn(client, 'get').mockResolvedValue({ data: {} });
  }
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  for (const toast of toastStore.getAll()) toastStore.remove(toast.id);
  localStorage.clear();
  sessionStorage.clear();
});

async function visit() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[`/map-center?field_id=${A.field_id}`]}><MapHub /></MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByTestId('two-year-imagery-timeline-toggle'));
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
}

async function switchTo(field: typeof A) {
  choose(field.field_id);
  await waitFor(() => expect(shownDates()).toEqual(DATES[field.field_id]));
}

it('lets the next field be prepared at once, and a late answer of the first writes nothing over it', async () => {
  await visit();
  fireEvent.click(prepare());
  expect(prepare()).toBeDisabled();

  await switchTo(B);
  expect(prepare()).toBeEnabled();
  expect(screen.queryByText(/جارٍ إنشاء خطة/)).not.toBeInTheDocument();
  fireEvent.click(prepare());
  expect(Object.keys(backfills)).toEqual([A.field_id, B.field_id]);

  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 3 }); });
  await settle();
  expect(shownDates()).toEqual(DATES[B.field_id]);
  expect(prepare()).toBeDisabled();
  expect(screen.getByText(/جارٍ إنشاء خطة/)).toBeInTheDocument();
  expect(toastStore.getAll().map(toast => toast.title).join()).toContain(A.name_ar);

  await act(async () => { backfills[B.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(prepare()).toBeEnabled());
  expect(shownDates()).toEqual(DATES[B.field_id]);
});

it('says which field a failed preparation was for, and shows the failure on that field only', async () => {
  await visit();
  fireEvent.click(prepare());
  await switchTo(B);
  await act(async () => { backfills[A.field_id].reject(new Error('raster down')); });
  await settle();
  expect(screen.queryByText('raster down')).not.toBeInTheDocument();
  expect(toastStore.getAll().map(toast => toast.title).join()).toContain(A.name_ar);
  expect(prepare()).toBeEnabled();
});

it('keeps the first field busy while its request is out, even after a visit elsewhere', async () => {
  await visit();
  fireEvent.click(prepare());
  await switchTo(B);
  await switchTo(A);
  expect(prepare()).toBeDisabled();
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(prepare()).toBeEnabled());
});

it('stops following a queued run of the field that was left', async () => {
  await visit();
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  expect(prepare()).toBeDisabled();
  vi.useFakeTimers();
  choose(B.field_id);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  vi.useRealTimers();
  await waitFor(() => expect(shownDates()).toEqual(DATES[B.field_id]));
  expect(prepare()).toBeEnabled();
});

it('returns from the terrain view to the chosen image date', async () => {
  await visit();
  const date = DATES[A.field_id][1];
  const picker = () => screen.getAllByDisplayValue((_, element) =>
    (element as HTMLSelectElement).value === date);
  fireEvent.click(document.querySelector(`[data-testid="imagery-timeline-items"] [data-date="${date}"]`)!);
  await waitFor(() => expect(picker().length).toBeGreaterThan(0));

  fireEvent.click(screen.getByTestId('btn-mode-3d'));
  expect(screen.queryByTestId('imagery-timeline-items')).not.toBeInTheDocument();
  await settle();
  fireEvent.click(screen.getByTestId('btn-mode-2d'));
  await settle();
  await waitFor(() => expect(picker().length).toBeGreaterThan(0));
});

it('never offers to process an image of the field that was left', async () => {
  await visit();
  const date = DATES[A.field_id][0];
  fireEvent.click(document.querySelector(`[data-testid="imagery-timeline-items"] [data-date="${date}"]`)!);
  expect(await screen.findByTestId('btn-process-date')).toBeInTheDocument();
  datesHeld = {};
  choose(B.field_id);
  await settle();
  expect(screen.queryByTestId('btn-process-date')).not.toBeInTheDocument();
  expect(shownDates()).toEqual([]);
});
