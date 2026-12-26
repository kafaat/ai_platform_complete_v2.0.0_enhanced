import { useLayoutEffect } from 'react';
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
const map = vi.hoisted(() => ({ shown: {} as Record<string, unknown>, drawn: [] as [unknown, string][] }));
vi.mock('../components/maphub/HubMap', () => ({
  default: function HubMap(props: Record<string, unknown>) {
    map.shown = props;
    // The page's words as drawn, before any effect of the screen runs.
    useLayoutEffect(() => { map.drawn.push([props.selectedId, document.body.textContent ?? '']); });
    return null;
  },
}));

const [A, B] = FIELDS;
const DATES: Record<string, string[]> = {
  [A.field_id]: ['2026-06-20', '2026-06-10'],
  [B.field_id]: ['2026-05-20', '2026-05-10'],
};
type Answer = { resolve: (data: unknown) => void; reject: (cause: Error) => void };
let backfills: Record<string, Answer>;
let datesHeld: Record<string, () => void> | null;
let runStatus: string;
let polls: string[];
let answers: Record<string, () => Promise<unknown>>;

const pathOf = (fieldId: string, tail: string) => `/api/v1/fields/${fieldId}/${tail}`;
const shownDates = () => screen.queryAllByTestId('imagery-timeline-items')
  .flatMap(list => [...list.querySelectorAll('[data-date]')].map(item => item.getAttribute('data-date')));
const prepare = () => screen.getByTestId('two-year-imagery-backfill').querySelector('button')!;
const choose = (fieldId: string) => fireEvent.change(
  screen.getByRole('option', { name: A.name_ar }).closest('select')!, { target: { value: fieldId } });
const pick = (date: string) => fireEvent.click(
  document.querySelector(`[data-testid="imagery-timeline-items"] [data-date="${date}"]`)!);
const titles = () => toastStore.getAll().map(toast => toast.title).join();
const settle = () => act(async () => { await new Promise(done => setTimeout(done, 0)); });

beforeEach(() => {
  backfills = {};
  datesHeld = null;
  runStatus = 'running';
  polls = [];
  answers = {};
  map.drawn = [];
  const user = { role: 'owner', tenant_id: 'map-switch', email: 'map-user@example.test' };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, 'map-switch');
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'session');
  useAuthStore.setState({ user, tenantId: 'map-switch', token: 'session', isAuthenticated: true });
  vi.spyOn(kongApi, 'get').mockImplementation(async path => {
    if (path === '/api/v1/fields') return { data: FIELDS };
    if (answers[path]) return { data: await answers[path]() };
    for (const [id, days] of Object.entries(DATES)) {
      if (path === pathOf(id, 'available-dates')) {
        if (datesHeld) await new Promise<void>(go => { datesHeld![id] = go; });
        return { data: { dates: days.map(date => ({ date, has_cog: false, scene_id: `scene-${id}-${date}` })) } };
      }
      if (path === pathOf(id, 'imagery/backfill/7')) {
        polls.push(id);
        return { data: { status: runStatus } };
      }
    }
    return { data: {} };
  });
  vi.spyOn(kongApi, 'post').mockImplementation(path => {
    if (answers[path]) return answers[path]().then(data => ({ data }));
    const id = Object.keys(DATES).find(fieldId => path === pathOf(fieldId, 'imagery/backfill'));
    if (!id) return Promise.resolve({ data: {} });
    return new Promise((resolve, reject) => {
      backfills[id] = { resolve: data => resolve({ data }), reject };
    });
  });
  for (const client of [indicatorsApi, rasterApi, soilApi, vegetationApi, weatherApi]) {
    vi.spyOn(client, 'get').mockImplementation(async path => (
      { data: answers[path] ? await answers[path]() : {} }));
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
  await switchTo(A);
  expect(screen.getByText('raster down')).toBeInTheDocument();
  expect(screen.queryByText(/جارٍ إنشاء خطة/)).not.toBeInTheDocument();
});

it('says how a run ended that ended while another field was shown', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await wait(3000);
  expect(screen.getByText(/backfill #7: running/)).toBeInTheDocument();
  choose(B.field_id);
  await wait(1000);
  runStatus = 'completed';
  await wait(6000);
  expect(screen.queryByText(/backfill #7/)).not.toBeInTheDocument();
  choose(A.field_id);
  await wait(1000);
  expect(screen.getByText(/backfill #7: completed/)).toBeInTheDocument();
  expect(screen.queryByText(/backfill #7: running/)).not.toBeInTheDocument();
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

it('follows a queued run quietly while another field is shown, and shows it again on return', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await wait(3000);
  expect(polls).toEqual([A.field_id]);
  expect(screen.getByText(/backfill #7: running/)).toBeInTheDocument();

  choose(B.field_id);
  await wait(6000);
  expect(polls.length).toBeGreaterThan(1);
  expect(shownDates()).toEqual(DATES[B.field_id]);
  expect(screen.queryByText(/backfill #7/)).not.toBeInTheDocument();
  expect(prepare()).toBeEnabled();

  choose(A.field_id);
  await wait(6000);
  expect(prepare()).toBeDisabled();
  runStatus = 'completed';
  await wait(6000);
  expect(screen.getByText(/backfill #7: completed/)).toBeInTheDocument();
  expect(titles()).toContain(`اكتمل backfill #7 — ${A.name_ar}`);
  expect(prepare()).toBeEnabled();
});

it('stops following a queued run when another person signs in', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(polls).toHaveLength(1);
  act(() => {
    const user = { role: 'owner', tenant_id: 'map-switch', email: 'next-user@example.test' };
    sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
    useAuthStore.setState({ user, tenantId: 'map-switch', token: 'session-2', isAuthenticated: true });
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(polls).toHaveLength(1);
});

it('stops following a queued run when the page is left', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  cleanup();
  await vi.advanceTimersByTimeAsync(20000);
  expect(polls).toEqual([A.field_id]);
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
  pick(DATES[A.field_id][0]);
  expect(await screen.findByTestId('btn-process-date')).toBeInTheDocument();
  for (const toast of toastStore.getAll()) toastStore.remove(toast.id);
  datesHeld = {};
  choose(B.field_id);
  await settle();
  expect(screen.queryByTestId('btn-process-date')).not.toBeInTheDocument();
  expect(shownDates()).toEqual([]);
  const offered = [...document.querySelectorAll('option')].map(option => option.value);
  expect(offered.filter(value => DATES[A.field_id].includes(value))).toEqual([]);
  // Nor is that date said to be missing under the name of the field now shown.
  expect(titles()).not.toContain('التاريخ غير مُجهَّز');
});

it('processing one field\'s image does not hold the same date of another', async () => {
  const shared = DATES[A.field_id][0];
  DATES[B.field_id].unshift(shared);
  try {
    const finish: Record<string, (data: unknown) => void> = {};
    for (const { field_id: id } of [A, B]) {
      answers[pathOf(id, 'imagery/process-date')] = () => new Promise(done => { finish[id] = done; });
    }
    await visit();
    pick(shared);
    fireEvent.click(await screen.findByTestId('btn-process-date'));
    expect(screen.getByTestId('btn-process-date')).toBeDisabled();
    await switchTo(B);
    pick(shared);
    expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
    fireEvent.click(screen.getByTestId('btn-process-date'));
    // The late answer of the first does not free the second.
    await act(async () => { finish[A.field_id]({}); });
    expect(screen.getByTestId('btn-process-date')).toBeDisabled();
    await act(async () => { finish[B.field_id]({}); });
    expect(screen.getByTestId('btn-process-date')).toBeEnabled();
  } finally {
    DATES[B.field_id].shift();
  }
});

it.each(['field', 'account'])('does not announce a late image result after a %s switch', async change => {
  let finish!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise(done => { finish = done; });
  await visit();
  pick(DATES[A.field_id][0]);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  expect(screen.getByTestId('btn-process-date')).toBeDisabled();
  if (change === 'field') {
    await switchTo(B);
  } else {
    act(() => {
      const user = { role: 'owner', tenant_id: 'map-switch', email: 'next-user@example.test' };
      sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
      useAuthStore.setState({ user, tenantId: 'map-switch', token: 'session-2', isAuthenticated: true });
    });
    await settle();
  }
  for (const toast of toastStore.getAll()) toastStore.remove(toast.id);
  await act(async () => { finish({ reused_existing_job: true, status: 'already_ready' }); });
  expect(toastStore.getAll().some(toast => toast.title === 'جاهز')).toBe(false);
});

it('a boundary restored on one field never offers its revisions on another', async () => {
  const history = (...revisions: number[]) => async () => ({ revisions: revisions.map(revision => ({ revision })) });
  answers[pathOf(A.field_id, 'geometry/history?limit=8')] = history(9, 4);
  let restored!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'geometry/revert/4')] = () => new Promise(done => { restored = done; });
  let arrive!: () => void;
  const held = new Promise<void>(go => { arrive = go; });
  answers[pathOf(B.field_id, 'geometry/history?limit=8')] = () => held.then(history(5, 2));
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  const offered = () => [...document.querySelectorAll('[data-testid^="revert-geometry-"]')]
    .map(button => button.getAttribute('data-testid'));

  await visit();
  await waitFor(() => expect(offered()).toEqual(['revert-geometry-4'])); // 9 is in force
  fireEvent.click(screen.getByTestId('revert-geometry-4'));
  await switchTo(B);
  expect(offered()).toEqual([]);
  expect(screen.getByText('سجلّ الحدود').parentElement!.parentElement).toHaveTextContent('سجلّ الحدود0');
  await act(async () => { arrive(); });
  await waitFor(() => expect(offered()).toEqual(['revert-geometry-2']));
  await act(async () => { restored({}); });
  await settle();
  await settle();
  expect(offered()).toEqual(['revert-geometry-2']);
});

it('draws no contour line or sampling point of the field that was left', async () => {
  const at = (id: string, tail: string) => `/v1/fields/${id}/${tail}`;
  const line = { type: 'Feature', properties: { elevation_m: 10 }, geometry: { type: 'MultiLineString', coordinates: [] } };
  const point = { type: 'Feature', properties: { point_id: 'p1' }, geometry: { type: 'Point', coordinates: [44, 15] } };
  answers[at(A.field_id, 'contours.geojson')] = async () => ({ computed: true, features: [line] });
  answers[at(A.field_id, 'soil/sampling-plan')] = async () => ({ computed: true, features: [point] });
  for (const tail of ['contours.geojson', 'soil/sampling-plan']) {
    answers[at(B.field_id, tail)] = () => new Promise(() => {});
  }
  await visit();
  fireEvent.click(screen.getByTestId('btn-contours'));
  fireEvent.click(screen.getByTestId('btn-soil-samples'));
  await waitFor(() => expect(map.shown.contours).toBeTruthy());
  await waitFor(() => expect(map.shown.soilSamplePoints).toHaveLength(1));
  await switchTo(B);
  expect([map.shown.contours, map.shown.soilSamplePoints]).toEqual([null, []]);
});

it('does not repeat under the next field why the first had no contours or sampling points', async () => {
  const at = (id: string, tail: string) => `/v1/fields/${id}/${tail}`;
  const refuse = (why: string) => async () => ({ computed: false, features: [], user_message: why });
  answers[at(A.field_id, 'contours.geojson')] = refuse('no elevation here');
  answers[at(A.field_id, 'soil/sampling-plan')] = refuse('no soil source here');
  await visit();
  fireEvent.click(screen.getByTestId('btn-contours'));
  fireEvent.click(screen.getByTestId('btn-soil-samples'));
  expect(await screen.findByText(/no elevation here/)).toBeInTheDocument();
  expect(await screen.findByText(/no soil source here/)).toBeInTheDocument();
  for (const tail of ['contours.geojson', 'soil/sampling-plan']) {
    answers[at(B.field_id, tail)] = () => new Promise(() => {});
  }
  await switchTo(B);
  const under = map.drawn.filter(([field]) => field === B.field_id).map(([, text]) => text);
  expect(under.length).toBeGreaterThan(0);
  expect(under.filter(text => /no (elevation|soil source) here/.test(text))).toEqual([]);
});

it('compares two dates of the field shown, not one of the field that was left', async () => {
  await visit();
  fireEvent.click(screen.getByTestId('btn-compare'));
  fireEvent.click(screen.getByRole('button', { name: 'تاريخان' }));
  fireEvent.change(screen.getByTestId('compare-right-date'), { target: { value: DATES[A.field_id][1] } });
  await waitFor(() => expect(map.shown.imageryDate).toBe(DATES[A.field_id][1])); // the right one
  choose(B.field_id);
  await waitFor(() => expect(map.shown.selectedId).toBe(B.field_id));
  expect(map.shown.imageryDate).toBeNull();
  expect(screen.getByTestId('compare-right-date')).toHaveValue('latest');
});

it.each(['next-farm', 'map-switch'])('an account change (to %s) clears the dates of the one before and asks again', async tenant => {
  let history = 0;
  answers[pathOf(A.field_id, 'geometry/history?limit=8')] = async () => { history += 1; return { revisions: [] }; };
  await visit();
  pick(DATES[A.field_id][1]);
  fireEvent.click(prepare());
  expect(screen.getByText(/جارٍ إنشاء خطة/)).toBeInTheDocument();
  datesHeld = {};
  act(() => {
    const user = { role: 'owner', tenant_id: tenant, email: 'next-user@example.test' };
    sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
    sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
    useAuthStore.setState({ user, tenantId: tenant, token: 'session-2', isAuthenticated: true });
  });
  await waitFor(() => expect(datesHeld![A.field_id]).toBeTruthy());
  expect(shownDates()).toEqual([]);
  datesHeld = null;
  // Nor what the one before was told about preparing images; the boundaries are asked for again.
  expect(screen.queryByText(/جارٍ إنشاء خطة/)).not.toBeInTheDocument();
  await waitFor(() => expect(history).toBe(2));
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 3 }); });
  await settle();
  expect(screen.queryByText(/تم تجهيز مهمة/)).not.toBeInTheDocument();
});

function changePerson() {
  act(() => {
    const user = { role: 'owner', tenant_id: 'map-switch', email: 'next-user@example.test' };
    sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
    useAuthStore.setState({ user, tenantId: 'map-switch', token: 'session-2', isAuthenticated: true });
  });
}

it('ignores a late backfill answer for the same field after a change of person', async () => {
  await visit();
  fireEvent.click(prepare());
  const old = backfills[A.field_id];
  changePerson();
  await settle();
  const dates = vi.fn(async () => ({ dates: DATES[B.field_id] }));
  answers[pathOf(A.field_id, 'available-dates')] = dates;
  await act(async () => { old.resolve({ jobs_scheduled: 3 }); });
  await settle();
  expect(dates).not.toHaveBeenCalled();
  expect(titles()).not.toContain(A.name_ar);
  expect(shownDates()).toEqual(DATES[A.field_id]);
});

it('does not unlock the next person’s run when the old request ends on the same field', async () => {
  await visit();
  fireEvent.click(prepare());
  const old = backfills[A.field_id];
  changePerson();
  await settle();
  expect(prepare()).toBeEnabled();
  fireEvent.click(prepare());
  const current = backfills[A.field_id];
  expect(current).not.toBe(old);
  await act(async () => { old.reject(new Error('previous owner error')); });
  await settle();
  expect(prepare()).toBeDisabled();
  expect(titles()).not.toContain(A.name_ar);
  await act(async () => { current.resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(prepare()).toBeEnabled());
});

it('keeps the new layer dates when a pending backfill refresh returns for the previous layer', async () => {
  await visit();
  const key = pathOf(A.field_id, 'available-dates');
  const pending: Array<(reply: unknown) => void> = [];
  fireEvent.click(prepare());
  answers[key] = () => new Promise(resolve => { pending.push(resolve); });
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  expect(pending).toHaveLength(2);
  const picker = screen.getByTestId('indicator-switcher').querySelector('select')!;
  const layer = picker.value === 'ndvi' ? 'ndmi' : 'ndvi';
  answers[key] = async () => ({ dates: DATES[B.field_id] });
  fireEvent.change(picker, { target: { value: layer } });
  await waitFor(() => expect(shownDates()).toEqual(DATES[B.field_id]));
  const stale = vi.fn(async () => ({ dates: DATES[A.field_id] }));
  answers[key] = stale;
  await act(async () => { pending.forEach(resolve => resolve({ dates: DATES[A.field_id] })); });
  await waitFor(() => expect(prepare()).toBeEnabled());
  expect(shownDates()).toEqual(DATES[B.field_id]);
  expect(stale).not.toHaveBeenCalled();
});

it('does not announce a previous account’s process-date result or unlock a new request', async () => {
  const finishes: Array<(data: unknown) => void> = [];
  answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise(done => finishes.push(done));
  await visit();
  pick(DATES[A.field_id][0]);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  changePerson();
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  pick(DATES[A.field_id][0]);
  const button = await screen.findByTestId('btn-process-date');
  expect(button).toBeEnabled();
  fireEvent.click(button);
  await act(async () => { finishes[0]({ reused_existing_job: true, status: 'already_ready' }); });
  expect(titles()).not.toContain('جاهز');
  expect(button).toBeDisabled();
  await act(async () => { finishes[1]({}); });
  expect(button).toBeEnabled();
});

it('removes the previous scene immediately when the indicator changes, without scheduling it', async () => {
  await visit();
  pick(DATES[A.field_id][0]);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
  const picker = screen.getByTestId('indicator-switcher').querySelector('select')!;
  datesHeld = {};
  fireEvent.change(picker, { target: { value: picker.value === 'ndvi' ? 'ndmi' : 'ndvi' } });
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
  expect(shownDates()).toEqual([]);
  expect(kongApi.post).not.toHaveBeenCalledWith(pathOf(A.field_id, 'imagery/process-date'), expect.anything());
});

it('offers a provider-only scene for explicit processing when the stored list is empty', async () => {
  const previous = vi.mocked(kongApi.get).getMockImplementation()!;
  vi.mocked(kongApi.get).mockImplementation(async (path, config) => {
    if (path !== pathOf(A.field_id, 'available-dates')) return previous(path, config);
    const provider = (config?.params as { include_provider?: boolean } | undefined)?.include_provider === true;
    return { data: { dates: provider ? DATES[A.field_id].map(date => ({
      date, has_cog: false, scene_id: `provider-${date}`, indices: [],
    })) : [] } };
  });
  await visit();
  const day = DATES[A.field_id][0];
  pick(day);
  await settle();
  const button = screen.queryByTestId('btn-process-date');
  expect(button).not.toBeNull();
  const path = pathOf(A.field_id, 'imagery/process-date');
  expect(kongApi.post).not.toHaveBeenCalledWith(path, expect.anything());
  fireEvent.click(button!);
  await settle();
  expect(kongApi.post).toHaveBeenCalledWith(path, expect.objectContaining({
    date: day, scene_id: `provider-${day}`,
  }));
});

it('uses ndsi when explicitly processing a salinity scene', async () => {
  await visit();
  const picker = screen.getByTestId('indicator-switcher').querySelector('select')!;
  fireEvent.change(picker, { target: { value: 'salinity' } });
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const day = DATES[A.field_id][0];
  pick(day);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  await settle();
  expect(kongApi.post).toHaveBeenCalledWith(
    pathOf(A.field_id, 'imagery/process-date'), expect.objectContaining({ date: day, index: 'ndsi' }),
  );
});
