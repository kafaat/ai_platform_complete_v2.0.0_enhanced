import { useLayoutEffect } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { FIELDS } from '../../e2e/fixtures/fields';
import { getAuthScope, STORAGE_KEYS } from '../lib/authStorage';
import { listDrawingSyncQueue, withDrawingOwnerScope } from '../components/maphub/drawing/drawingOfflineSync';
import { useAuthStore } from '../hooks/useAuth';
import { authApi, indicatorsApi, kongApi, rasterApi, soilApi, vegetationApi, weatherApi } from '../services/api';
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
type DatesAsked = { index?: string; include_provider?: boolean; months?: number } | undefined;
let answers: Record<string, (params?: DatesAsked) => Promise<unknown>>;

const ADAPTER = kongApi.defaults.adapter;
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
  vi.spyOn(kongApi, 'get').mockImplementation(async (path, config) => {
    if (path === '/api/v1/fields') return { data: FIELDS };
    if (answers[path]) return { data: await answers[path](config?.params as DatesAsked) };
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
  kongApi.defaults.adapter = ADAPTER;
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

const USER = { role: 'owner', tenant_id: 'map-switch', email: 'map-user@example.test' };
const signIn = (user: typeof USER) => act(() => {
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: 'map-switch', token: `session-${user.email}`, isAuthenticated: true });
});
const nextPerson = async (fakeClock = false) => {
  signIn({ ...USER, email: 'next-user@example.test' });
  if (fakeClock) await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  else await settle();
};

// WebGIS R6 (the owner's patch): a late answer speaks to the person it was asked by, of its own field.
it.each(['field', 'account'])('a late image result after a change of %s is told to its asker by its field\'s name', async change => {
  for (const [data, title] of [[{ reused_existing_job: true, status: 'already_ready' }, 'جاهز'], [{}, 'بدأت المعالجة'], [null, 'تعذّرت المعالجة']] as const) {
    let finish!: () => void;
    answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise((done, fail) => {
      finish = () => (data ? done(data) : fail(new Error('late')));
    });
    await visit();
    pick(DATES[A.field_id][0]);
    fireEvent.click(await screen.findByTestId('btn-process-date'));
    expect(screen.getByTestId('btn-process-date')).toBeDisabled();
    if (change === 'field') await switchTo(B); else await nextPerson();
    await act(async () => { finish(); });
    if (change === 'field') expect(titles()).toContain(`${title} — ${A.name_ar}`);
    else expect(titles()).not.toContain(title);
    cleanup();
    signIn(USER);
  }
});

it('two images of one field are each held until their own answer', async () => {
  const [first, second] = DATES[A.field_id];
  const finish: Array<(data: unknown) => void> = [];
  answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise(done => { finish.push(done); });
  await visit();
  for (const date of [first, second]) {
    pick(date);
    fireEvent.click(await screen.findByTestId('btn-process-date'));
  }
  pick(first);
  expect(screen.getByTestId('btn-process-date')).toBeDisabled();
  await act(async () => { finish[0]({ reused_existing_job: true, status: 'already_ready' }); });
  expect(screen.getByTestId('btn-process-date')).toBeEnabled();
  expect(toastStore.getAll().map(toast => toast.message).join()).toContain(first);
});

it.each(['start', 'follow'])('tells the next person nothing of a preparation that fails at %s', async at => {
  await visit();
  if (at === 'follow') vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(prepare());
  let fail = () => backfills[A.field_id].reject(new Error('late'));
  if (at === 'follow') {
    // Six unanswered questions in a row end the run as failed: the last one is held.
    const asked: Array<() => void> = [];
    answers[pathOf(A.field_id, 'imagery/backfill/7')] = () => new Promise((_done, no) => {
      asked.push(() => no(new Error('late')));
    });
    await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
    for (let n = 0; n < 5; n += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(5100); });
      await act(async () => { asked[n](); });
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(5100); });
    fail = asked[5];
  }
  await nextPerson(at === 'follow');
  expect(prepare()).toBeEnabled();
  await act(async () => { fail(); });
  expect(titles()).not.toContain('فشل');
});

it.each(['accepted', 'refused'])('tells its asker of a preparation %s after the page was left', async end => {
  await visit();
  fireEvent.click(prepare());
  cleanup();
  await act(async () => {
    if (end === 'accepted') backfills[A.field_id].resolve({ mode: 'async', run_id: 7 });
    else backfills[A.field_id].reject(new Error('late'));
  });
  expect(titles()).toContain(`${end === 'accepted' ? 'في الطابور' : 'فشل تجهيز 24 شهر تاريخية'} — ${A.name_ar}`);
  await settle();
  expect(polls).toEqual([]);
});

it('tells the next person nothing of a preparation that ends after the page was left', async () => {
  await visit();
  fireEvent.click(prepare());
  cleanup();
  signIn({ ...USER, email: 'next-user@example.test' });
  await act(async () => { backfills[A.field_id].reject(new Error('late')); });
  expect(titles()).toBe('');
});

it('one date is held for the index asked for, not for another', async () => {
  answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise(() => {});
  await visit();
  pick(DATES[A.field_id][0]);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  expect(screen.getByTestId('btn-process-date')).toBeDisabled();
  const indexes = [...document.querySelectorAll('select')].find(list => list.querySelector('option[value="ndmi"]'))!;
  fireEvent.change(indexes, { target: { value: 'ndmi' } });
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  if (!screen.queryByTestId('btn-process-date')) pick(DATES[A.field_id][0]);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
});

it('never puts the image dates read for one person on the screen of the next', async () => {
  await visit();
  fireEvent.click(prepare());
  const read: Array<(data: unknown) => void> = [];
  answers[pathOf(A.field_id, 'available-dates')] = () => new Promise(done => { read.push(done); });
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(read.length).toBeGreaterThan(0));
  const [...before] = read;
  delete answers[pathOf(A.field_id, 'available-dates')];
  await nextPerson();
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const asked = vi.mocked(kongApi.get).mock.calls.length;
  await act(async () => {
    before.forEach(done => done({ dates: [{ date: '2026-01-01', has_cog: false, scene_id: 'first' }] }));
  });
  await settle();
  expect(shownDates()).toEqual(DATES[A.field_id]);
  // Nor is anything more asked in the next person's name.
  expect(vi.mocked(kongApi.get).mock.calls).toHaveLength(asked);
});

it('tells the next person nothing of a run that ended while its image dates were read', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  let read = () => {};
  const held = new Promise<void>(go => { read = go; });
  answers[pathOf(A.field_id, 'available-dates')] = () => held.then(() => ({ dates: [] }));
  runStatus = 'completed';
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(polls).toHaveLength(1);
  await nextPerson(true);
  await act(async () => { read(); });
  expect(titles()).not.toContain('اكتمل');
});

it('never puts the boundary history read for one person on the screen of the next', async () => {
  const history = (...revisions: number[]) => ({ revisions: revisions.map(revision => ({ revision })) });
  const path = pathOf(A.field_id, 'geometry/history?limit=8');
  answers[path] = async () => history(9, 4);
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  fireEvent.click(await screen.findByTestId('revert-geometry-4'));
  let read!: (data: unknown) => void;
  answers[path] = () => new Promise(done => { read = done; });
  await waitFor(() => expect(read).toBeDefined());
  const late = read;
  answers[path] = async () => history(8, 3);
  await nextPerson();
  await act(async () => { late(history(10, 9)); });
  await settle();
  expect(screen.queryByTestId('revert-geometry-9')).not.toBeInTheDocument();
});

it('a run nobody follows any more is not shown as running to its asker on return', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(screen.getByText(/backfill #7: running/)).toBeInTheDocument();
  await nextPerson(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  signIn(USER);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  expect(screen.queryByText(/backfill #7/)).not.toBeInTheDocument();
  expect(prepare()).toBeEnabled();
});

it('a person\'s image and boundary requests do not hold those of the next', async () => {
  answers[pathOf(A.field_id, 'geometry/history?limit=8')] = async () => ({ revisions: [{ revision: 9 }, { revision: 4 }] });
  answers[pathOf(A.field_id, 'imagery/process-date')] = () => new Promise(() => {});
  let restored!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'geometry/revert/4')] = () => new Promise(done => { restored = done; });
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  pick(DATES[A.field_id][0]);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  fireEvent.click(await screen.findByTestId('revert-geometry-4'));
  expect(screen.getByTestId('revert-geometry-4')).toBeDisabled();
  await nextPerson();
  pick(DATES[A.field_id][0]);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
  expect(await screen.findByTestId('revert-geometry-4')).toBeEnabled();
  // The next person restores too: the first one's answer does not free that.
  answers[pathOf(A.field_id, 'geometry/revert/4')] = () => new Promise(() => {});
  fireEvent.click(screen.getByTestId('revert-geometry-4'));
  await act(async () => { restored({}); });
  expect(screen.getByTestId('revert-geometry-4')).toBeDisabled();
});

it('a boundary request holds its own field until its answer, which names that field', async () => {
  const history = async () => ({ revisions: [{ revision: 9 }, { revision: 4 }] });
  for (const { field_id: id } of [A, B]) answers[pathOf(id, 'geometry/history?limit=8')] = history;
  let restored!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'geometry/revert/4')] = () => new Promise(done => { restored = done; });
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  fireEvent.click(await screen.findByTestId('revert-geometry-4'));
  await switchTo(B);
  expect(await screen.findByTestId('revert-geometry-4')).toBeEnabled();
  await switchTo(A);
  expect(await screen.findByTestId('revert-geometry-4')).toBeDisabled();
  await switchTo(B);
  await act(async () => { restored({}); });
  expect(titles()).toContain(`تم استرجاع الحدود — ${A.name_ar}`);
  await switchTo(A);
  expect(await screen.findByTestId('revert-geometry-4')).toBeEnabled();
});

it('says that a run was followed no further, not that it still runs', async () => {
  await visit();
  const told = vi.spyOn(toastStore, 'add');
  vi.useFakeTimers();
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  for (let minute = 0; minute < 8; minute += 1) {
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  }
  expect(polls).toHaveLength(80);
  expect(screen.getByText(/backfill #7/)).toHaveTextContent('توقّفت المتابعة');
  expect(told).toHaveBeenLastCalledWith('info', `توقّفت متابعة backfill #7 — ${A.name_ar}`, expect.any(String));
  expect(prepare()).toBeEnabled();
});

it('a failure of the last question alone does not say that the run failed', async () => {
  await visit();
  const told = vi.spyOn(toastStore, 'add');
  answers[pathOf(A.field_id, 'imagery/backfill/7')] = async () => {
    polls.push(A.field_id);
    if (polls.length === 80) throw new Error('late');
    return { status: 'running' };
  };
  vi.useFakeTimers();
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  for (let minute = 0; minute < 8; minute += 1) {
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  }
  expect(polls).toHaveLength(80);
  expect(told).toHaveBeenLastCalledWith('info', `توقّفت متابعة backfill #7 — ${A.name_ar}`, expect.any(String));
});

it('a run that ends while its asker has left the page is still told to them', async () => {
  await visit();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let answer!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'imagery/backfill/7')] = () => new Promise(done => { answer = done; });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  cleanup();
  await act(async () => { answer({ status: 'completed' }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  expect(titles()).toContain(`اكتمل backfill #7 — ${A.name_ar}`);
});

it('a history that cannot be read after a restore does not say that the restore failed', async () => {
  const history = pathOf(A.field_id, 'geometry/history?limit=8');
  answers[history] = async () => ({ revisions: [{ revision: 9 }, { revision: 4 }] });
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  const button = await screen.findByTestId('revert-geometry-4');
  answers[history] = async () => { throw new Error('no history'); };
  fireEvent.click(button);
  await waitFor(() => expect(screen.getByTestId('revert-geometry-4')).toBeEnabled());
  expect(titles()).toContain('تم استرجاع الحدود');
  expect(titles()).not.toContain('تعذّر استرجاع الحدود');
});

it.each(['a run', 'a boundary'])('asks nothing in the next person\'s name once %s was answered', async what => {
  const history = pathOf(A.field_id, 'geometry/history?limit=8');
  answers[history] = async () => ({ revisions: [{ revision: 9 }, { revision: 4 }] });
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  let answer!: (data: unknown) => void;
  if (what === 'a run') {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers[pathOf(A.field_id, 'imagery/backfill/7')] = () => new Promise(done => { answer = done; });
    fireEvent.click(prepare());
    await act(async () => { backfills[A.field_id].resolve({ mode: 'async', run_id: 7 }); });
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  } else {
    answers['/api/v1/fields'] = () => new Promise(done => { answer = () => done(FIELDS); });
    vi.mocked(kongApi.get).mockImplementation((get => async (path: string) => (
      path === '/api/v1/fields' ? { data: await answers[path]() } : get(path)
    ))(vi.mocked(kongApi.get).getMockImplementation()!) as never);
    fireEvent.click(await screen.findByTestId('revert-geometry-4'));
  }
  await waitFor(() => expect(answer).toBeDefined());
  const late = answer;
  answers['/api/v1/fields'] = async () => FIELDS;
  await nextPerson(what === 'a run');
  const asked = vi.mocked(kongApi.get).mock.calls.length;
  await act(async () => { late({ status: 'completed' }); });
  await act(async () => { await Promise.resolve(); });
  expect(vi.mocked(kongApi.get).mock.calls.slice(asked)).toEqual([]);
});

it('tells the next person nothing of a preparation accepted late', async () => {
  await visit();
  fireEvent.click(prepare());
  await nextPerson();
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 3 }); });
  expect(titles()).not.toContain(A.name_ar);
});

it.each(['restored', 'refused'])('tells the next person nothing of a boundary %s for the one before', async end => {
  let finish!: (data: unknown) => void;
  answers[pathOf(A.field_id, 'geometry/history?limit=8')] = async () => ({ revisions: [{ revision: 9 }, { revision: 4 }] });
  answers[pathOf(A.field_id, 'geometry/revert/4')] = () => new Promise((done, no) => {
    finish = data => (end === 'restored' ? done(data) : no(new Error('late')));
  });
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  await visit();
  fireEvent.click(await screen.findByTestId('revert-geometry-4'));
  await nextPerson();
  await act(async () => { finish({}); });
  expect(titles()).not.toContain('الحدود');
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

it('puts a device where it was installed, and one without a record at its field', async () => {
  const device = { type: 'actuator', name: 'صمّام', online: true, last_seen_at: null };
  answers['/api/v1/devices'] = async () => [
    { ...device, device_id: 'placed', field_id: A.field_id, installation: { lat: 15.123, lon: 44.321, height_m: 2 } },
    { ...device, device_id: 'refused', field_id: A.field_id, installation: null, installation_refused: true },
    { ...device, device_id: 'nowhere', field_id: null, installation: null },
  ];
  await visit();
  expect(map.shown.deviceMarkers).toEqual([]);
  fireEvent.click(screen.getByTestId('btn-devices'));
  await waitFor(() => expect(map.shown.deviceMarkers).toHaveLength(2));
  const [placed, refused] = map.shown.deviceMarkers as Record<string, unknown>[];
  expect(placed).toMatchObject({ id: 'placed', installed: true, lat: 15.123, lng: 44.321 });
  expect(refused).toMatchObject({ id: 'refused', installed: false, refused: true });
  expect([refused.lat, refused.lng]).not.toEqual([15.123, 44.321]);
  const asked = vi.mocked(kongApi.get).mock.calls.find(([path]) => path === '/api/v1/devices');
  expect(asked?.[1]).toEqual({ params: { include_installation: true } });
});

const refusal = (status: number) => Object.assign(new Error('no'), { isAxiosError: true, response: { status } });
// The dates each layer has; every reading is kept, to be answered when the test says so.
const layerDates = (days: Record<string, object[]>) => {
  const held: Array<{ index?: string; months?: number; provider: boolean; answer: (dates?: object[]) => void; fail: (status?: number) => void }> = [];
  const state = { hold: false, held };
  answers[pathOf(A.field_id, 'available-dates')] = params => new Promise((done, reject) => {
    const index = params?.index;
    const answer = (dates = days[index ?? '']) => done({ dates });
    const fail = (status = 503) => reject(refusal(status));
    if (state.hold) held.push({ index, months: params?.months, provider: !!params?.include_provider, answer, fail });
    else answer();
  });
  return state;
};
const layers = () => [...document.querySelectorAll('select')].find(list => list.querySelector('option[value="ndmi"]'))!;
const showLayer = (id: string) => fireEvent.change(layers(), { target: { value: id } });
const day = (date: string, more: object = {}) => ({ date, has_cog: false, scene_id: `scene-${date}`, ...more });

it('a run that ends after a change of layer reads the dates of the layer shown', async () => {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const days = { ndvi: [day('2026-03-01')], ndmi: [day('2026-04-01')] };
  const dates = layerDates(days);
  fireEvent.click(prepare());
  dates.hold = true;
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  expect(dates.held.map(read => read.index)).toEqual(['ndvi', 'ndvi']);
  const late = dates.held.splice(0);
  dates.hold = false;
  showLayer('ndmi');
  await waitFor(() => expect(shownDates()).toEqual(['2026-04-01']));
  days.ndmi = [day('2026-04-09')];
  await act(async () => { late.forEach(read => read.answer()); });
  await waitFor(() => expect(prepare()).toBeEnabled());
  expect(shownDates()).toEqual(['2026-04-09']);
});

it('the dates of the last layer are not shown while those of the new one are read', async () => {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const dates = layerDates({ ndvi: [day('2026-03-01')], ndmi: [day('2026-04-01')] });
  fireEvent.click(prepare());
  dates.hold = true;
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  showLayer('ndmi');
  await waitFor(() => expect(dates.held.map(read => read.index)).toEqual(['ndvi', 'ndvi', 'ndmi', 'ndmi']));
  await act(async () => { dates.held.slice(0, 2).forEach(read => read.answer()); });
  await settle();
  expect(shownDates()).toEqual([]);
});

it('an earlier reading of the dates does not replace a later one', async () => {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  fireEvent.click(prepare());
  const dates = layerDates({ ndmi: [day('2026-04-09')] });
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  dates.hold = false;
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(shownDates()).toEqual(['2026-04-09']));
  await act(async () => { dates.held.forEach(read => read.answer([day('2026-04-01')])); });
  await settle();
  expect(shownDates()).toEqual(['2026-04-09']);
});

it('a change of layer takes the dates of the last one away at once, and keeps the chosen day', async () => {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const chosen = DATES[A.field_id][0];
  pick(chosen);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  const dates = layerDates({ ndmi: [day(chosen, { has_cog: true, indices: ['ndmi'] })] });
  dates.hold = true;
  showLayer('ndmi');
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
  expect(shownDates()).toEqual([]);
  await waitFor(() => expect(dates.held).toHaveLength(2));
  // Nothing is said of a day before the new layer's dates are known.
  expect(titles()).toBe('');
  await act(async () => { dates.held.forEach(read => read.answer()); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  expect(titles()).toBe('');
  expect(map.shown.imageryDate).toBe(chosen);
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
});

it('says once that the chosen day is not prepared for the layer shown', async () => {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const [chosen] = DATES[A.field_id];
  layerDates({ ndvi: [day(chosen, { has_cog: true })], ndmi: [day(chosen)] });
  pick(chosen);
  await waitFor(() => expect(titles()).toBe('التاريخ غير مُجهَّز'));
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  showLayer('ndmi');
  await waitFor(() => expect(titles()).toBe('التاريخ غير مُجهَّز'));
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
});

// A run ends while the dates of a layer chosen meanwhile are read: the screen's own two reads are
// asked first, the run's two after them, and each may be answered in any order or fail.
async function runEndsWhileALayerIsRead(chosen?: string) {
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  if (chosen) pick(chosen);
  await settle();
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  fireEvent.click(screen.getByTestId('imagery-backfill-month-options').querySelector('button')!); // three months
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(dates.held).toHaveLength(4));
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  // Both ask for the months chosen for the run.
  const asked = [['ndmi', false, undefined], ['ndmi', true, 3]];
  expect(dates.held.map(read => [read.index, read.provider, read.months])).toEqual([...asked, ...asked]);
  const [ownPrepared, ownTimeline, runPrepared, runTimeline] = dates.held;
  return { dates, own: [ownPrepared, ownTimeline], run: [runPrepared, runTimeline] };
}

it('a layer with nothing prepared is told so once, whichever reading of its dates comes first', async () => {
  const [chosen, other] = DATES[A.field_id];
  const { dates, own, run } = await runEndsWhileALayerIsRead(chosen);
  const known = [day(chosen), day(other)];
  await act(async () => { run[0].answer([]); run[1].answer(known); });
  await waitFor(() => expect(titles()).toBe('التاريخ غير مُجهَّز'));
  await act(async () => { own[0].answer([]); own[1].answer(known); });
  await settle();
  expect(titles()).toBe('التاريخ غير مُجهَّز');
  expect(map.shown.imageryDate).toBe(chosen);
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  // The same day read again says nothing more; another day does.
  await waitFor(() => expect(dates.held).toHaveLength(6)); // the run reads them once more at its end
  await act(async () => { dates.held[4].answer([]); dates.held[5].answer(known); });
  await waitFor(() => expect(prepare()).toBeEnabled());
  expect(titles()).not.toContain('التاريخ غير مُجهَّز');
  pick(other);
  await waitFor(() => expect(titles()).toContain('التاريخ غير مُجهَّز'));
});

it.each(['run first', 'layer first'])('one failed read of the dates loses nothing of the other (%s)', async order => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  const first = () => act(async () => { run[0].fail(); run[1].answer([day(chosen)]); });
  const second = () => act(async () => { own[0].answer([day(chosen)]); own[1].answer([]); });
  await (order === 'run first' ? first() : second());
  await (order === 'run first' ? second() : first());
  await settle();
  expect(shownDates()).toEqual([chosen]);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
  expect(titles()).toBe('التاريخ غير مُجهَّز');
});

it('an earlier reading does not make a prepared day unprepared', async () => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  await act(async () => { run.forEach(read => read.answer([day(chosen, { has_cog: true })])); });
  await act(async () => { own[0].answer([day(chosen)]); own[1].fail(); });
  await settle();
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
  expect(shownDates()).toEqual([chosen]);
});

it('a day only the provider has is offered for processing, under the name its layer is stored by', async () => {
  const [chosen] = DATES[A.field_id];
  const newer = '2027-01-09';
  const asked: unknown[] = [];
  vi.mocked(kongApi.post).mockImplementation(async (path, body) => {
    if (path === pathOf(A.field_id, 'imagery/process-date')) asked.push(body);
    return { data: {} };
  });
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('salinity');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  // The two answers of raster: what is stored, and what is stored with what the provider has.
  await act(async () => { dates.held[0].answer([]); dates.held[1].answer([day(newer), day(chosen)]); });
  await waitFor(() => expect(shownDates()).toEqual([newer, chosen]));
  pick(chosen);
  await waitFor(() => expect(titles()).toContain('التاريخ غير مُجهَّز'));
  expect(asked).toEqual([]);
  fireEvent.click(await screen.findByTestId('btn-process-date'));
  await waitFor(() => expect(asked).toEqual([
    expect.objectContaining({ date: chosen, index: 'ndsi', scene_id: `scene-${chosen}` })]));
});

it('a processed day of salinity is ready, though it is stored as NDSI: nothing for processing', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('salinity');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  const stored = [day(chosen, { has_cog: true, indices: ['ndsi'] })];
  await act(async () => { dates.held[0].answer(stored); dates.held[1].answer(stored); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await waitFor(() => expect(map.shown?.imageryDate).toBe(chosen));
  await settle();
  expect(titles()).not.toContain('التاريخ غير مُجهَّز');
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
});

it('a day the strip says is ready brings no notice when the stored list does not know it: nothing for processing', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  await act(async () => { dates.held[0].answer([]); dates.held[1].answer([day(chosen, { has_cog: true })]); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await settle();
  expect(titles()).not.toContain('التاريخ غير مُجهَّز');
});

it('a day that the strip says is ready is not offered for processing', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  await act(async () => { dates.held[0].fail(); dates.held[1].answer([day(chosen, { has_cog: true })]); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await settle();
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
});

it('a refusal is the last word on the readings asked before it', async () => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  await act(async () => { own[0].answer([day(chosen)]); own[1].answer([day(chosen)]); });
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
  expect(document.querySelector(`option[value="${chosen}"]`)).not.toBeNull();
  await act(async () => { run.forEach(read => read.fail(403)); });
  await waitFor(() => expect(shownDates()).toEqual([]));
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
  // Nor does a list of days to choose from, filled by the prepared ones, still name it.
  expect(document.querySelector(`option[value="${chosen}"]`)).toBeNull();
});

it('an answer asked before a refusal and given after it brings nothing back', async () => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  await act(async () => { run.forEach(read => read.fail(403)); });
  await act(async () => { own.forEach(read => read.answer([day(chosen)])); });
  await settle();
  expect(shownDates()).toEqual([]);
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
});

it('another window of months is read anew, and the answer for the last one is dropped', async () => {
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  fireEvent.click(screen.getByTestId('imagery-backfill-month-options').querySelector('button')!); // three months
  await waitFor(() => expect(dates.held).toHaveLength(4));
  expect(dates.held.map(read => read.months)).toEqual([undefined, 24, undefined, 3]);
  const [prepared, timeline, ...anew] = dates.held;
  await act(async () => { prepared.answer([day('2024-12-30')]); timeline.answer([day('2024-12-30')]); });
  await settle();
  expect(shownDates()).toEqual([]);
  await act(async () => { anew.forEach(read => read.answer([day('2026-04-09')])); });
  await waitFor(() => expect(shownDates()).toEqual(['2026-04-09']));
});

it('a day prepared for another index is not taken as prepared for the layer shown', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  pick(chosen);
  layerDates({ ndmi: [day(chosen, { has_cog: true, indices: ['ndvi'] })] });
  toastStore.getAll().forEach(toast => toastStore.remove(toast.id));
  showLayer('ndmi');
  await waitFor(() => expect(titles()).toBe('التاريخ غير مُجهَّز'));
});

it('a refusal of an earlier reading clears nothing of a later one', async () => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  await act(async () => { run.forEach(read => read.answer([day(chosen)])); });
  await act(async () => { own.forEach(read => read.fail(403)); });
  await settle();
  expect(shownDates()).toEqual([chosen]);
});

it('prepared days fill the strip only while its own reading has never succeeded', async () => {
  const known = DATES[A.field_id];
  const { dates, own, run } = await runEndsWhileALayerIsRead();
  await act(async () => { own[0].answer([day(known[0])]); own[1].fail(); });
  await waitFor(() => expect(shownDates()).toEqual([known[0]]));
  await act(async () => { run[0].answer([day(known[0])]); run[1].answer(known.map(date => day(date))); });
  await waitFor(() => expect(shownDates()).toEqual(known));
  await waitFor(() => expect(dates.held).toHaveLength(6));
  await act(async () => { dates.held[4].answer([day(known[0])]); dates.held[5].fail(); });
  await settle();
  expect(shownDates()).toEqual(known);
});

it('a chosen day that the layer does not have goes, also when a run read its dates', async () => {
  const { own, run } = await runEndsWhileALayerIsRead(DATES[A.field_id][0]);
  await act(async () => { run.forEach(read => read.answer([day('2026-04-09')])); });
  await act(async () => { own.forEach(read => read.answer([day('2026-04-09')])); });
  await waitFor(() => expect(shownDates()).toEqual(['2026-04-09']));
  expect(map.shown.imageryDate).toBeNull();
});

it.each([[503, DATES[A.field_id][0]], [403, DATES[A.field_id][0]]])(
  'a read of the dates that fails (%s) does not take the chosen day', async (status, chosen) => {
    const { own, run } = await runEndsWhileALayerIsRead(chosen);
    await act(async () => { [...own, ...run].forEach(read => read.fail(status)); });
    await settle();
    expect(shownDates()).toEqual([]);
    expect(titles()).not.toContain('التاريخ غير مُجهَّز');
    expect(map.shown.imageryDate).toBe(chosen);
  });

it.each([[503, 1], [401, 0], [403, 0]])('after a failed read (%s) of the same layer %s known days stay', async (status, left) => {
  await visit();
  showLayer('ndvi');
  const dates = layerDates({ ndvi: [day('2026-03-01')] });
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(shownDates()).toEqual(['2026-03-01']));
  await waitFor(() => expect(prepare()).toBeEnabled());
  dates.hold = true;
  fireEvent.click(prepare());
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(dates.held).toHaveLength(2));
  await act(async () => { dates.held.forEach(read => read.fail(status)); });
  await settle();
  expect(shownDates()).toHaveLength(left);
});

it('dates read for the field before are not shown for the next one', async () => {
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  datesHeld = {};
  choose(B.field_id);
  await waitFor(() => expect(datesHeld![B.field_id]).toBeTruthy());
  await act(async () => { dates.held.forEach(read => read.answer([day('2026-04-01')])); });
  await settle();
  expect(shownDates()).toEqual([]);
});

it.each([401, 403])('devices refused (%s) stay away while later reads fail, and come back with one that succeeds', async status => {
  const read = [{ device_id: 'placed', field_id: A.field_id, type: 'actuator', name: 'صمّام', online: true,
    last_seen_at: null, installation: { lat: 15.123, lon: 44.321, height_m: 2 } }];
  answers['/api/v1/devices'] = async () => read;
  vi.useFakeTimers({ shouldAdvanceTime: true });
  await visit();
  fireEvent.click(screen.getByTestId('btn-devices'));
  await waitFor(() => expect(map.shown.deviceMarkers).toHaveLength(1));
  for (const [answer, shown] of [
    [async () => { throw refusal(status); }, 0], [async () => { throw refusal(503); }, 0], [async () => read, 1],
  ] as const) {
    answers['/api/v1/devices'] = vi.fn(answer);
    await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
    expect(answers['/api/v1/devices']).toHaveBeenCalled();
    expect(map.shown.deviceMarkers).toHaveLength(shown);
  }
});

it.each([[403, 0], [500, 1]])('after a refusal (%s) of the devices, %s stay where they were read', async (status, left) => {
  const read = [{ device_id: 'placed', field_id: A.field_id, type: 'actuator', name: 'صمّام', online: true,
    last_seen_at: null, installation: { lat: 15.123, lon: 44.321, height_m: 2 } }];
  answers['/api/v1/devices'] = async () => read;
  vi.useFakeTimers({ shouldAdvanceTime: true });
  await visit();
  fireEvent.click(screen.getByTestId('btn-devices'));
  await waitFor(() => expect(map.shown.deviceMarkers).toHaveLength(1));
  const refused = vi.fn(async () => { throw refusal(status); });
  answers['/api/v1/devices'] = refused;
  await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
  expect(refused).toHaveBeenCalled();
  expect(map.shown.deviceMarkers).toHaveLength(left);
});

it('a run that ends under the raw image reads the dates of every layer', async () => {
  await visit();
  showLayer('truecolor');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  fireEvent.click(prepare());
  const dates = layerDates({ '': [day('2026-03-01')] });
  await act(async () => { backfills[A.field_id].resolve({ jobs_scheduled: 1 }); });
  await waitFor(() => expect(shownDates()).toEqual(['2026-03-01']));
  expect(dates.held).toEqual([]);
});

it.each([
  { indices: ['ndvi'], ready_indices: ['ndvi'], ready: false },
  { indices: ['ndvi', 'truecolor'], ready_indices: ['ndvi'], ready: false },
  { indices: ['truecolor'], ready_indices: [], ready: false },
  { indices: [], ready_indices: undefined, ready: false },
  { indices: ['ndvi', 'truecolor'], ready_indices: ['truecolor'], ready: true },
])('raw imagery readiness depends on the products stored for the day ($indices)', async ({ indices, ready_indices, ready }) => {
  const [chosen] = DATES[A.field_id];
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const dates = layerDates({});
  dates.hold = true;
  showLayer('truecolor');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  const stored = [day(chosen, { has_cog: true, indices, ready_indices, provider_scene: day(chosen) })];
  await act(async () => { dates.held[0].answer(stored); dates.held[1].answer(stored); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await settle();
  if (ready) {
    expect(screen.queryByTestId('btn-process-date')).toBeNull();
    expect(titles()).not.toContain('التاريخ غير مُجهَّز');
  } else {
    expect(screen.getByTestId('btn-process-date')).toBeEnabled();
    expect(titles()).toContain('التاريخ غير مُجهَّز');
  }
});

it.each([true, false])('the newer strip decides readiness (%s) if the stored read failed', async ready => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  await act(async () => { own.forEach(read => read.answer([day(chosen, { has_cog: !ready })])); });
  await act(async () => { run[0].fail(); run[1].answer([day(chosen, { has_cog: ready })]); });
  await settle();
  if (ready) expect(screen.queryByTestId('btn-process-date')).toBeNull();
  else expect(screen.getByTestId('btn-process-date')).toBeEnabled();
});

it.each([true, false])('a newer stored rejection supersedes an older ready strip when the strip refresh fails (stored days read before: %s)', async readBefore => {
  const [chosen] = DATES[A.field_id];
  const { own, run } = await runEndsWhileALayerIsRead(chosen);
  const ready = [day(chosen, { has_cog: true, ready_indices: ['ndmi'] })];
  await act(async () => {
    if (readBefore) own[0].answer(ready); else own[0].fail();
    own[1].answer(ready);
  });
  await act(async () => {
    run[0].answer([day(chosen, { has_cog: true, indices: ['ndvi', 'ndmi'], ready_indices: ['ndvi'] })]);
    run[1].fail();
  });
  await settle();
  expect(screen.getByTestId('btn-process-date')).toBeEnabled();
});

it('stored days asked for earlier do not replace those asked for later', async () => {
  const [chosen, other] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  for (const [layer, held] of [['ndmi', 2], ['ndre', 4], ['ndmi', 6]] as const) {
    showLayer(layer);
    await waitFor(() => expect(dates.held).toHaveLength(held));
  }
  const ready = { has_cog: true, indices: ['ndmi'], ready_indices: ['ndmi'] };
  await act(async () => { dates.held[4].answer([day(chosen, ready)]); dates.held[5].fail(); });
  await act(async () => { dates.held[0].answer([day(other, ready)]); dates.held[1].fail(); });
  await settle();
  expect(shownDates()).toEqual([chosen]);
});

it('an answer asked for without a layer does not say that the raw image is ready', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  showLayer('truecolor');
  await settle();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('__none__');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  showLayer('truecolor');
  await waitFor(() => expect(dates.held).toHaveLength(4));
  const stored = [day(chosen, { has_cog: true, indices: ['ndvi'], ready_indices: ['ndvi'], provider_scene: day(chosen) })];
  await act(async () => { dates.held[0].answer(stored); dates.held[1].answer(stored); });
  await settle();
  expect(shownDates()).toEqual([]);
  await act(async () => { dates.held[2].answer(stored); dates.held[3].answer(stored); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  expect(await screen.findByTestId('btn-process-date')).toBeEnabled();
});

it('the picture of a day is of a product that is ready', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const stored = day(chosen, { has_cog: true, indices: ['ndvi', 'truecolor'], ready_indices: ['ndvi'] });
  layerDates({ ndvi: [stored] });
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  expect(screen.getByTestId('imagery-thumb-img').getAttribute('src')).toContain('index=ndvi');
});

it.each(['latest', 'chosen'])('a comparison under the raw image reads the stored image of its own layers (%s)', async which => {
  const [chosen, other] = DATES[A.field_id];
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const dates = layerDates({});
  dates.hold = true;
  showLayer('truecolor');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  const products = ['ndvi', 'evi', 'savi', 'ndmi', 'ndre'];
  const stored = [
    day(chosen, { has_cog: true, indices: products, ready_indices: products }),
    day(other, { has_cog: true, indices: ['truecolor'], ready_indices: ['truecolor'] }),
  ];
  await act(async () => { dates.held.forEach(read => read.answer(stored)); });
  await waitFor(() => expect(shownDates()).toEqual([chosen, other]));
  if (which === 'chosen') pick(chosen);
  fireEvent.click(screen.getByTestId('btn-compare'));
  await waitFor(() => expect(map.shown.indicatorId).not.toBe('truecolor'));
  expect(products).toContain(map.shown.indicatorId); // the right pane, drawn last
  expect(map.shown.preferPersistedCog).toBe(true);
  // Two dates of the left layer, the raw image: both days are offered, one of them ready.
  fireEvent.click(screen.getByRole('button', { name: 'تاريخان' }));
  const offered = [...screen.getByTestId('compare-right-date').querySelectorAll('option')].map(option => option.textContent);
  expect(offered.slice(1)).toEqual([chosen, `${other} · جاهز`]);
});

it('the strip keeps the hour and the cloud of its own answer when the stored one has none', async () => {
  const [chosen] = DATES[A.field_id];
  const { own } = await runEndsWhileALayerIsRead();
  const ready = { has_cog: true, indices: ['ndmi'], ready_indices: ['ndmi'] };
  await act(async () => {
    own[0].answer([day(chosen, ready)]);
    own[1].answer([day(chosen, { ...ready, acquisition_datetime: `${chosen}T07:31:09Z`, cloud_cover: 12 })]);
  });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  expect(screen.getByTestId('imagery-capture-time')).toHaveTextContent('07:31 UTC');
  expect(screen.getByTestId('imagery-timeline-items')).toHaveTextContent('غيوم 12%');
});

it('what one layer has not ready says nothing of the next layer', async () => {
  const [chosen] = DATES[A.field_id];
  const ready = [day(chosen, { has_cog: true, indices: ['ndmi'], ready_indices: ['ndmi'] })];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  showLayer('ndre');
  await waitFor(() => expect(dates.held).toHaveLength(4));
  await act(async () => { dates.held[2].answer(ready); dates.held[3].fail(); });
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(6));
  await act(async () => { dates.held[0].answer(ready); dates.held[1].answer(ready); });
  await act(async () => { dates.held[4].fail(); dates.held[5].fail(); });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await settle();
  expect(screen.queryByTestId('btn-process-date')).toBeNull();
});

it('a refusal still holds after another layer was shown, also when an earlier one arrives last', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  showLayer('ndre');
  await waitFor(() => expect(dates.held).toHaveLength(4));
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(6));
  await act(async () => { dates.held[4].fail(403); dates.held[5].fail(403); });
  showLayer('ndre');
  await waitFor(() => expect(dates.held).toHaveLength(8));
  await act(async () => { dates.held[2].fail(403); dates.held[3].fail(403); });
  showLayer('ndmi');
  await waitFor(() => expect(dates.held).toHaveLength(10));
  await act(async () => { dates.held[0].answer([day(chosen)]); dates.held[1].answer([day(chosen)]); });
  await settle();
  expect(shownDates()).toEqual([]);
});

it('an earlier refusal arriving last lets in no answer asked for before the newest one', async () => {
  const [chosen] = DATES[A.field_id];
  await visit();
  const dates = layerDates({});
  dates.hold = true;
  for (const [layer, held] of [['ndmi', 2], ['ndre', 4], ['ndmi', 6]] as const) {
    showLayer(layer);
    await waitFor(() => expect(dates.held).toHaveLength(held));
  }
  // The newest question is refused first, then the oldest; the one between them is answered.
  await act(async () => { dates.held[4].fail(403); dates.held[5].fail(403); });
  await act(async () => { dates.held[0].fail(403); dates.held[1].fail(403); });
  showLayer('ndre');
  await waitFor(() => expect(dates.held).toHaveLength(8));
  await act(async () => { dates.held[2].answer([day(chosen)]); dates.held[3].answer([day(chosen)]); });
  await settle();
  expect(shownDates()).toEqual([]);
});

it.each(['product', 'provider', 'missing-id', 'absent', 'wrong-day', 'legacy'])('binds the raw processing request to its own scene (%s)', async kind => {
  const [chosen] = DATES[A.field_id];
  const asked: unknown[] = [];
  vi.mocked(kongApi.post).mockImplementation(async (path, body) => {
    if (path === pathOf(A.field_id, 'imagery/process-date')) asked.push(body);
    return { data: {} };
  });
  await visit();
  showLayer('ndvi');
  await waitFor(() => expect(shownDates()).toEqual(DATES[A.field_id]));
  const dates = layerDates({});
  dates.hold = true;
  showLayer('truecolor');
  await waitFor(() => expect(dates.held).toHaveLength(2));
  const other = { has_cog: true, scene_id: 'only-ndvi' };
  const raw = { has_cog: false, scene_id: 'raw-scene', acquisition_datetime: chosen + 'T09:10:00Z' };
  const sceneMap = kind === 'product' ? { ndvi: other, truecolor: raw }
    : kind === 'missing-id' ? { ndvi: other, truecolor: { ...raw, scene_id: null } } : { ndvi: other };
  const rows = [day(chosen, {
    ...other, indices: ['ndvi', 'truecolor'], ready_indices: ['ndvi'],
    ...(kind === 'legacy' ? {} : {
      scene_by_index: sceneMap,
      provider_scene: kind === 'wrong-day' ? { ...raw, acquisition_datetime: '1997-01-01T10:00:00Z' }
        : kind === 'absent' ? null : { ...raw, scene_id: 'provider-scene' },
    }),
  })];
  // The stored read does not ask the provider; only the second response can supply that ID.
  await act(async () => {
    dates.held[0].answer(rows.map(row => ({ ...row, provider_scene: null })));
    dates.held[1].answer(rows);
  });
  await waitFor(() => expect(shownDates()).toEqual([chosen]));
  pick(chosen);
  await settle();
  expect(asked).toEqual([]);
  if (kind === 'product' || kind === 'provider' || kind === 'missing-id') {
    fireEvent.click(screen.getByTestId('btn-process-date'));
    await waitFor(() => expect(asked).toEqual([expect.objectContaining({
      index: 'truecolor', date: chosen, scene_id: kind === 'product' ? 'raw-scene' : 'provider-scene',
    })]));
  } else {
    expect(screen.queryByTestId('btn-process-date')).toBeNull();
  }
});

const season = (field: typeof A, id: string, status = 'active') => ({
  field_id: field.field_id, season_id: id, status, crops: ['wheat'], sowing_date: '2026-11-01',
});

/** Records what is stored as a drawing; every other POST keeps its answer. */
function drawingsStored() {
  const stored: { properties: { seasonId?: string } }[] = [];
  const post = vi.mocked(kongApi.post).getMockImplementation()!;
  vi.mocked(kongApi.post).mockImplementation((path, body, ...rest) => {
    if (path !== '/api/v1/drawing-features') return post(path, body, ...rest);
    stored.push(body as { properties: { seasonId?: string } });
    return Promise.resolve({ data: body });
  });
  return stored;
}
const SEASONLESS = 'حُفظ الرسم بلا موسم';

it.each([
  ['one active season', [season(A, 'old', 'closed'), season(A, 'now')], 'مربوطة بالموسم', 'now', false],
  ['only a planned one', [season(A, 'later', 'planned')], 'لا موسم نشط', undefined, false],
  ['two active seasons', [season(A, 'one'), season(A, 'two')], 'الموسم غير مؤكَّد', undefined, true],
  ['a season of another field', [season(B, 'other')], 'الموسم غير مؤكَّد', undefined, true],
  ['no answer', null, 'الموسم غير مؤكَّد', undefined, true],
])('stores a zone under the field\'s own season: %s', async (_, seasons, label, id, warned) => {
  answers[pathOf(A.field_id, 'seasons')] = async () => {
    if (!seasons) throw new Error('unreachable');
    return seasons;
  };
  const stored = drawingsStored();
  const toast = vi.spyOn(toastStore, 'add');
  await visit();
  fireEvent.click(screen.getByTestId('btn-zone-designer'));
  const panel = await screen.findByTestId('zone-designer-panel');
  await waitFor(() => expect(panel).toHaveTextContent(label));
  fireEvent.click(screen.getByTestId('btn-create-zone-from-field'));
  await waitFor(() => expect(stored).toHaveLength(1));
  expect(stored[0].properties.seasonId).toBe(id);
  await waitFor(() => expect(toast).toHaveBeenCalled());
  await waitFor(() => expect(screen.getByTestId('btn-create-zone-from-field')).toBeEnabled());
  expect(toast.mock.calls.some(call => call[1] === SEASONLESS)).toBe(warned);
});

it('waits for the season of a zone saved before the seasons list has answered', async () => {
  let answer!: (seasons: unknown[]) => void;
  const held = new Promise<unknown[]>(done => { answer = done; });
  answers[pathOf(A.field_id, 'seasons')] = () => held;
  const stored = drawingsStored();
  await visit();
  fireEvent.click(screen.getByTestId('btn-zone-designer'));
  expect(await screen.findByTestId('zone-designer-panel')).toHaveTextContent('جارٍ التحقق من الموسم');
  fireEvent.click(screen.getByTestId('btn-create-zone-from-field'));
  await act(async () => { await Promise.resolve(); });
  expect(stored).toEqual([]);
  await act(async () => { answer([season(A, 'now')]); await held; });
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual(['now']));
});

it('stores a pivot under the season known when it is saved, not when it was drawn', async () => {
  let answer!: (seasons: unknown[]) => void;
  const held = new Promise<unknown[]>(done => { answer = done; });
  answers[pathOf(A.field_id, 'seasons')] = () => held;
  const stored = drawingsStored();
  await visit();
  fireEvent.click(screen.getByTestId('btn-pivot-designer'));
  await waitFor(() => expect(map.shown.onAddPivotDraft).toBeTypeOf('function'));
  act(() => { (map.shown.onAddPivotDraft as (lat: number, lng: number) => void)(15.5, 44.2); });
  const save = await screen.findByTestId('btn-save-pivot-drafts');
  // Closed, the designer still tells the season of what is left to save.
  fireEvent.click(screen.getByTestId('btn-pivot-designer'));
  await act(async () => { answer([season(A, 'now')]); await held; });
  await waitFor(() => expect(screen.getByTestId('pivot-designer-panel')).toHaveTextContent('مربوط بالموسم'));
  fireEvent.click(save);
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual(['now']));
});

it.each([
  ['one active season', [season(A, 'now')], 'مربوط بالموسم', 'now', false],
  ['two active seasons', [season(A, 'one'), season(A, 'two')], 'الموسم غير مؤكَّد', undefined, true],
])('tells the pivot designer the season before anything is drawn, and warns when unsure: %s', async (_, seasons, label, id, warned) => {
  answers[pathOf(A.field_id, 'seasons')] = async () => seasons;
  const stored = drawingsStored();
  await visit();
  fireEvent.click(screen.getByTestId('btn-pivot-designer'));
  await waitFor(() => expect(screen.getByTestId('pivot-designer-panel')).toHaveTextContent(label));
  act(() => { (map.shown.onAddPivotDraft as (lat: number, lng: number) => void)(15.5, 44.2); });
  fireEvent.click(await screen.findByTestId('btn-save-pivot-drafts'));
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual([id]));
  await waitFor(() => expect(titles()).toContain('Pivot'));
  expect(titles().includes(SEASONLESS)).toBe(warned);
});

/** The save button of a zone, or of a pivot drawn first. */
async function readyToSave(what: string) {
  if (what === 'a zone') {
    fireEvent.click(screen.getByTestId('btn-zone-designer'));
    return screen.findByTestId('btn-create-zone-from-field');
  }
  fireEvent.click(screen.getByTestId('btn-pivot-designer'));
  await waitFor(() => expect(map.shown.onAddPivotDraft).toBeTypeOf('function'));
  act(() => { (map.shown.onAddPivotDraft as (lat: number, lng: number) => void)(15.5, 44.2); });
  return screen.findByTestId('btn-save-pivot-drafts');
}

it.each(['a zone', 'a pivot'])('keeps %s for its owner when the session has expired before the save', async what => {
  const errors = vi.spyOn(console, 'error');
  // The real client finds the expiry, on the first request of the save, and signs the person out.
  const token = (seconds: number) => ['h', btoa(JSON.stringify({ exp: Date.now() / 1000 + seconds })), 's'].join('.');
  const get = vi.mocked(kongApi.get).getMockImplementation()!;
  vi.mocked(kongApi.get).mockRestore();
  vi.mocked(kongApi.post).mockRestore();
  const sent: string[] = [];
  kongApi.defaults.adapter = async config => {
    sent.push(`${config.method} ${config.url}`);
    const { data } = await get(config.url!, config) as { data: unknown };
    return { data, status: 200, statusText: '', headers: {}, config };
  };
  const leave = () => { void useAuthStore.getState().logout(); };
  vi.spyOn(authApi, 'post').mockResolvedValue({ data: {} });
  window.addEventListener('sahool:auth:unauthorized', leave);
  try {
    answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'now')];
    sessionStorage.setItem(STORAGE_KEYS.accessToken, token(3600));
    await visit();
    const save = await readyToSave(what);
    const owner = getAuthScope()!;
    await settle();
    sent.length = 0;
    sessionStorage.setItem(STORAGE_KEYS.accessToken, token(-3600));
    fireEvent.click(save);
    await waitFor(() => expect(withDrawingOwnerScope(owner, () => listDrawingSyncQueue())).toHaveLength(1));
    const [kept] = withDrawingOwnerScope(owner, () => listDrawingSyncQueue());
    expect(kept.feature).toMatchObject({
      kind: what === 'a zone' ? 'management-zone' : 'pivot', properties: { fieldId: A.field_id } });
    expect(getAuthScope()).toBeNull();
    expect(sent.filter(request => request.startsWith('post'))).toEqual([]);
    expect(errors.mock.calls.flat().join(' ')).not.toContain('skipToken');
  } finally {
    window.removeEventListener('sahool:auth:unauthorized', leave);
  }
});

it.each(['a zone', 'a pivot'])('says that %s was kept without a season even when the map has moved to another field', async what => {
  let fail!: (cause: Error) => void;
  const held = new Promise<unknown[]>((_, refuse) => { fail = refuse; });
  answers[pathOf(A.field_id, 'seasons')] = () => held;
  const stored = drawingsStored();
  await visit();
  fireEvent.click(await readyToSave(what));
  await switchTo(B);
  await act(async () => { fail(new Error('unreachable')); await held.catch(() => undefined); });
  await waitFor(() => expect(stored).toHaveLength(1));
  await waitFor(() => expect(titles()).toContain(SEASONLESS));
});

it('gives no word on the season of pivots that were all refused, and keeps them from being cleared meanwhile', async () => {
  let answer!: (seasons: unknown[]) => void;
  const held = new Promise<unknown[]>(done => { answer = done; });
  answers[pathOf(A.field_id, 'seasons')] = () => held;
  await visit();
  const save = await readyToSave('a pivot');
  const post = vi.mocked(kongApi.post).getMockImplementation()!;
  vi.mocked(kongApi.post).mockImplementation((path, ...rest) => (path === '/api/v1/drawing-features'
    ? Promise.reject(Object.assign(new Error('refused'), { response: { status: 422, data: {} } })) : post(path, ...rest)));
  expect(screen.getByTestId('btn-clear-pivot-drafts')).toBeEnabled();
  fireEvent.click(save);
  expect(screen.getByTestId('btn-clear-pivot-drafts')).toBeDisabled();
  await act(async () => { answer([season(A, 'one'), season(A, 'two')]); await held; });
  await waitFor(() => expect(titles()).toContain('تعذّر حفظ تصاميم Pivot'));
  expect(titles()).not.toContain(SEASONLESS);
  expect(screen.getByTestId('btn-clear-pivot-drafts')).toBeEnabled();
});

it.each(['a zone', 'a pivot'])('stores %s for nobody when the person changes while the season is asked', async what => {
  let answer!: (seasons: unknown[]) => void;
  const held = new Promise<unknown[]>(done => { answer = done; });
  answers[pathOf(A.field_id, 'seasons')] = () => held;
  const stored = drawingsStored();
  await visit();
  fireEvent.click(await readyToSave(what));
  await nextPerson();
  await act(async () => { answer([season(A, 'now')]); await held; });
  await settle();
  expect(stored).toEqual([]);
});

it.each(['a zone', 'a pivot'])('tells the next person nothing of the missing season of %s', async what => {
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'one'), season(A, 'two')];
  await visit();
  const save = await readyToSave(what);
  let answer!: () => void;
  const post = vi.mocked(kongApi.post).getMockImplementation()!;
  vi.mocked(kongApi.post).mockImplementation((path, body, ...rest) => (path === '/api/v1/drawing-features'
    ? new Promise(done => { answer = () => done({ data: body }); }) : post(path, body, ...rest)));
  fireEvent.click(save);
  await waitFor(() => expect(answer).toBeTypeOf('function'));
  await nextPerson();
  await act(async () => { answer(); });
  await settle();
  expect(titles()).not.toContain(SEASONLESS);
});

it('offers to delete a field with an active season and lets the server refuse', async () => {
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'now')];
  await visit();
  fireEvent.click(screen.getByTestId('btn-zone-designer'));
  expect(await screen.findByText(/يرفض الخادم حذفه حتى يُغلق الموسم/)).toBeInTheDocument();
  fireEvent.click(screen.getByTestId('delete-selected-field'));
  expect(titles()).not.toContain('لا يمكن حذف الحقل');
  expect(await screen.findByRole('alertdialog').catch(() => screen.findByRole('dialog'))).toBeInTheDocument();
});

it('stores a zone under the season that replaced the one on screen', async () => {
  let current = 'old';
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, current)];
  const stored = drawingsStored();
  await visit();
  fireEvent.click(screen.getByTestId('btn-zone-designer'));
  await waitFor(() => expect(screen.getByTestId('zone-designer-panel')).toHaveTextContent('مربوطة بالموسم'));
  current = 'new';
  fireEvent.click(screen.getByTestId('btn-create-zone-from-field'));
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual(['new']));
  // Asked and stored as the person who pressed save, so another session cannot do it for them.
  expect(kongApi.get).toHaveBeenCalledWith(pathOf(A.field_id, 'seasons'), { expectedAuthScope: getAuthScope() });
  expect(kongApi.post).toHaveBeenCalledWith(
    '/api/v1/drawing-features', stored[0], expect.objectContaining({ expectedAuthScope: getAuthScope() }));
});

it('stops saying a pivot is tied to a season that the save found closed, and stores it as its owner', async () => {
  let status = 'active';
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'now', status)];
  const stored = drawingsStored();
  await visit();
  const save = await readyToSave('a pivot');
  const panel = screen.getByTestId('pivot-designer-panel');
  await waitFor(() => expect(panel).toHaveTextContent('مربوط بالموسم'));
  status = 'closed';
  fireEvent.click(save);
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual([undefined]));
  await waitFor(() => expect(panel).toHaveTextContent('لا موسم نشط'));
  expect(kongApi.post).toHaveBeenCalledWith(
    '/api/v1/drawing-features', stored[0], expect.objectContaining({ expectedAuthScope: getAuthScope() }));
});

it('stops saying a zone is tied to a season that the save found closed', async () => {
  let status = 'active';
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'now', status)];
  const stored = drawingsStored();
  await visit();
  fireEvent.click(screen.getByTestId('btn-zone-designer'));
  const panel = screen.getByTestId('zone-designer-panel');
  await waitFor(() => expect(panel).toHaveTextContent('مربوطة بالموسم'));
  expect(screen.getByText(/يرفض الخادم حذفه حتى يُغلق الموسم/)).toBeInTheDocument();
  status = 'closed';
  fireEvent.click(screen.getByTestId('btn-create-zone-from-field'));
  await waitFor(() => expect(stored.map(d => d.properties.seasonId)).toEqual([undefined]));
  await waitFor(() => expect(panel).toHaveTextContent('لا موسم نشط'));
  expect(screen.queryByText(/يرفض الخادم حذفه حتى يُغلق الموسم/)).toBeNull();
});

it('reads the sowing depth of the season the seasons list names, and of no other field', async () => {
  const errors = vi.spyOn(console, 'error');
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, 'now')];
  answers[pathOf(B.field_id, 'seasons')] = async () => [season(B, 'next', 'planned')];
  const asked: string[] = [];
  answers[pathOf(A.field_id, 'seasons/now/state')] = async params => {
    if ((params as { include_sowing_depth?: boolean })?.include_sowing_depth) asked.push('now');
    throw new Error('no evidence');
  };
  // The other expert cards are not under test: they get the refusal they already show.
  const get = vi.mocked(kongApi.get).getMockImplementation()!;
  vi.mocked(kongApi.get).mockImplementation(async (path, config) => {
    const known = path === '/api/v1/fields' || answers[path] || /available-dates$/.test(path)
      || FIELDS.some(field => path === `/api/v1/fields/${field.field_id}`);
    if (!known) throw new Error('not in this test');
    return get(path, config);
  });
  localStorage.setItem('sahool:fieldview:mode', 'expert');
  await visit();
  const read = () => screen.getByText('قراءة الأدلة الحقلية');
  await waitFor(() => expect(read()).toBeEnabled());
  fireEvent.click(read());
  await waitFor(() => expect(asked).toEqual(['now']));
  expect(await screen.findByText(/تعذّر قراءة الأدلة الحقلية/)).toBeInTheDocument();
  await switchTo(B);
  await waitFor(() => expect(read()).toBeDisabled());
  expect(errors.mock.calls.flat().join(' ')).not.toContain('same key');
  await switchTo(A);
  // A repeated key leaves the card of the field left behind on the screen.
  for (const card of ['crop-knowledge', 'what-if-scenarios', 'planting-advisor', 'specialty-crops']) {
    expect(screen.getAllByTestId(card), card).toHaveLength(1);
  }
});

it.each([['on', true], ['off', false], ['unread', null]])(
  'offers the economic comparison only where the field has it switched on: %s', async (_, economics) => {
    const field = `/api/v1/fields/${A.field_id}`;
    let asked = 0;
    const get = vi.mocked(kongApi.get).getMockImplementation()!;
    vi.mocked(kongApi.get).mockImplementation(async (path, config) => {
      if (path === field && (config?.params as { view?: string } | undefined)?.view === 'integrations') {
        asked += 1;
        if (economics === null) throw new Error('settings unread');
        const links = { salinity: false, stress: false, observations: false, economics, manual: false, leases: false };
        return { data: { tenant_id: 'map-switch', farm_id: 'farm-1', field_id: A.field_id, season_id: null, device_id: null, links } };
      }
      if (path !== '/api/v1/fields' && path !== field && !/available-dates$/.test(path)) throw new Error('not in this test');
      return get(path, config);
    });
    localStorage.setItem('sahool:fieldview:mode', 'expert');
    await visit();
    const card = await screen.findByTestId('what-if-scenarios');
    await waitFor(() => expect(asked).toBeGreaterThan(0));
    await settle();
    await settle();
    const tab = () => within(card).queryByRole('button', { name: 'الاقتصاد' });
    if (economics) await waitFor(() => expect(tab()).toBeInTheDocument());
    else expect(tab()).not.toBeInTheDocument();
  });

it('renders scoped ledger values and a read-failure warning on the actual map screen', async () => {
  const id = 'ledger-read-s1';
  answers[pathOf(A.field_id, 'seasons')] = async () => [season(A, id)];
  const reply = {
    season_id: id, profitability: {
      season_id: id, revenue: 230, total_cost: 100, gross_margin: 130, margin_percent: 56.5,
      yield_quantity: null, unit: null, cost_per_unit: null, revenue_per_unit: null, currency: 'USD',
    },
  };
  let failure: 'none' | 'transient' | 'forbidden' = 'none';
  const path = `/api/v1/farm-ledger/profitability/${id}`;
  answers[path] = async () => {
    if (failure === 'transient') throw new Error('temporary ledger read failure');
    if (failure === 'forbidden') throw Object.assign(new Error('forbidden'), { response: { status: 403 } });
    return reply;
  };
  answers['/api/v1/farm-ledger/summary'] = async () => ({ summary: null });
  answers[`/api/v1/farm-ledger/variance/${id}`] = async () => ({ season_id: id, variance: [], recommendations: [] });
  answers[`/api/v1/farm-ledger/economic-state/${id}`] = async () => ({ season_id: id, economic_state: null });
  const get = vi.mocked(kongApi.get).getMockImplementation()!;
  vi.mocked(kongApi.get).mockImplementation(async (url, config) => {
    const known = url === '/api/v1/fields' || answers[url] || /available-dates$/.test(url)
      || FIELDS.some(field => url === `/api/v1/fields/${field.field_id}`);
    if (!known) throw new Error('not in this test');
    return get(url, config);
  });
  localStorage.setItem('sahool:fieldview:mode', 'expert');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[`/map-center?field_id=${A.field_id}`]}><MapHub /></MemoryRouter>
  </QueryClientProvider>);
  const card = await screen.findByTestId('season-profitability');
  await waitFor(() => expect(card).toHaveTextContent('230 USD'));
  expect(within(card).queryByTestId('season-profitability-read-failed')).not.toBeInTheDocument();
  failure = 'transient';
  await act(async () => { await client.invalidateQueries({ queryKey: ['season-profitability', id] }); });
  await waitFor(() => expect(within(card).getByTestId('season-profitability-read-failed')).toBeInTheDocument());
  expect(card).toHaveTextContent('230 USD');
  expect(card).not.toHaveTextContent('لا بيانات ربحيّة بعد');
  expect(card).not.toHaveTextContent('رابح');
  failure = 'forbidden';
  await act(async () => { await client.invalidateQueries({ queryKey: ['season-profitability', id] }); });
  await waitFor(() => expect(card).not.toHaveTextContent('230 USD'));
  expect(within(card).getByTestId('season-profitability-read-failed')).toBeInTheDocument();
});
