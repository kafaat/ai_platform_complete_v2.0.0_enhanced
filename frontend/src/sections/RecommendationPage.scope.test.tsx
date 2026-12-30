import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import RecommendationPage from './RecommendationPage';

const selection = vi.hoisted(() => ({
  fieldId: 'A',
  options: [{ id: 'A', name: 'الحقل الأول' }, { id: 'B', name: 'الحقل الثاني' }],
}));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => selection }));

function login(token: string) {
  const user = { id: 17, email: 'farmer@example.test', role: 'owner', tenant_id: 'tenant' };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', user.tenant_id);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: user.tenant_id, token, isAuthenticated: true, isDemoMode: false });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (e: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function setup(crops: string[] = ['tomato']) {
  login('first');
  const client = new QueryClient();
  const season = (id: string, field_id: string) => [{field_id, season_id: id, crops, status: 'active'}];
  vi.spyOn(kongApi, 'get').mockImplementation(async path => {
    const id = path.split('/')[4];
    return { data: path.endsWith('/seasons') ? season('one', id) : {field_id: id, recommendations: []} };
  });
  const post = vi.spyOn(kongApi, 'post');
  const page = () => <QueryClientProvider client={client}><RecommendationPage /></QueryClientProvider>;
  const { rerender } = render(page());
  return {
    post,
    select: (id: string) => { selection.fieldId = id; rerender(page()); },
    changeSeason: () => client.setQueriesData(
      { predicate: q => q.queryKey[0] === 'seasons' }, season('two', 'A')),
  };
}
const requestButton = () => screen.getByRole('button', {name: 'اطلب توصية'});
async function submit() {
  await waitFor(() => expect(requestButton()).toBeEnabled(), { timeout: 3000 });
  fireEvent.click(requestButton());
}
function answer(headline: string, persisted?: boolean) {
  return { status: 200, data: { delivered: true, persisted, rec_id: 'rec', recommendation: {headline} } };
}
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  selection.fieldId = 'A';
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

describe('integrated recommendation display', () => {
  it.each(['success', 'failure'])('ignores stale %s after field A → B → A', async outcome => {
    const { select, post } = setup();
    const first = deferred<ReturnType<typeof answer>>();
    post.mockReturnValueOnce(first.promise).mockResolvedValueOnce(answer('التوصية الحالية', false));
    await submit();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    select('B');
    select('A');
    await submit();
    expect(await screen.findByText('التوصية الحالية')).toBeVisible();
    expect(screen.getByText(/ولم تُحفظ/)).toBeVisible();
    await act(async () => {
      if (outcome === 'failure') first.reject(new Error('old failure'));
      else first.resolve(answer('توصية سابقة'));
    });
    expect(screen.queryByText('توصية سابقة')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('التوصية الحالية')).toBeVisible();
    expect(post).toHaveBeenCalledTimes(2);
    expect(post).toHaveBeenLastCalledWith('/api/v1/recommendations/for-field',
      expect.objectContaining({crop:'طماطم',field_id:'A'}),
      expect.objectContaining({expectedAuthScope: '["tenant","17"]'}));
    select('B');
    expect(screen.queryByText('التوصية الحالية')).toBeNull();
    expect(screen.queryByRole('button', {name:'استماع'})).toBeNull();
  });

  it('requires explicit crop when the season has no single supported crop', async () => {
    const { post } = setup(['vegetables']);
    post.mockResolvedValueOnce(answer('توصية'));
    expect(await screen.findByRole('option', {name:/اختر المحصول/})).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('combobox', {name:/المحصول/})).toBeEnabled());
    expect(requestButton()).toBeDisabled();
    fireEvent.change(screen.getByRole('combobox', {name:/المحصول/}), {target: {value:'شعير'}});
    await submit();
    expect(await screen.findByText(/لم يتأكد حفظ/)).toBeInTheDocument();
    expect(screen.getByText(/مرحلة النموّ من سجلات الحقل/)).toBeVisible();
    expect(screen.queryByPlaceholderText('tillering')).toBeNull();
    expect(post.mock.calls[0][1]).not.toHaveProperty('growth_stage');
    fireEvent.change(screen.getByPlaceholderText('farm_01'), {target: {value:'farm_b'}});
    expect(screen.queryByText('توصية')).toBeNull();
  });

  it('invalidates visible state on season change and a fresh login', async () => {
    const { post, changeSeason } = setup();
    post.mockResolvedValueOnce(answer('قديم', true)).mockResolvedValueOnce(answer('جديد', true));
    await submit();
    expect(await screen.findByText('قديم')).toBeInTheDocument();
    expect(screen.getByText(/حُفظت التوصية/)).toBeInTheDocument();
    act(() => { changeSeason(); });
    await waitFor(() => expect(screen.queryByText('قديم')).toBeNull());
    await submit();
    expect(await screen.findByText('جديد')).toBeVisible();
    act(() => login('second'));
    expect(screen.queryByText('جديد')).toBeNull();
  });
});

it.each(['envelope', 'recommendation'])('keeps review-only results read-only at %s level', async level => {
  const { post } = setup();
  post.mockResolvedValueOnce({ status: 200, data: {
    delivered: true, rec_id: 'saved', snapshot_id: 'snapshot-1', persisted: true, requires_review: level === 'envelope',
    recommendation: { headline: 'اروِ ٣٠ مم', requires_review: level === 'recommendation', next_action_ar: 'تعليمة محجوبة' },
  } });
  await submit();
  expect(await screen.findByText('مسودة بانتظار المراجعة')).toBeVisible();
  expect(screen.queryByText('اروِ ٣٠ مم')).toBeNull();
  expect(screen.getByText('snapshot-1')).toBeVisible();
  expect(screen.getByText('saved')).toBeVisible();
  expect(screen.getByText(/للمراجعة البشريّة فقط/)).toBeVisible();
  expect(screen.queryByText('تعليمة محجوبة')).toBeNull();
  expect(screen.queryByRole('button', {name:/التفاصيل التقنية|استماع|تنفيذ|قبول/})).toBeNull();
});

it.each([
  [409, 'field_context_changed', /تغيّر سياق الحقل/],
  [422, 'crop_mismatch', /لا يطابق الموسم النشط/],
] as const)('clears a previous result on a %s refusal', async (status, detail, message) => {
  const { post } = setup();
  post.mockResolvedValueOnce(answer('توصية قديمة', true)).mockResolvedValueOnce({ status, data: { detail } });
  await submit();
  expect(await screen.findByText('توصية قديمة')).toBeVisible();
  await submit();
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByText('توصية قديمة')).toBeNull();
  expect(screen.queryByRole('button', {name:'استماع'})).toBeNull();
  expect(post).toHaveBeenCalledTimes(2);
});

const retryLabel = 'أعد المحاولة بنفس الطلب';

it('replays only the original command on explicit retry and blocks silent re-keying on conflict', async () => {
  const { post } = setup();
  post.mockRejectedValueOnce(new Error('network lost'))
    .mockResolvedValueOnce({ status: 503, data: {detail: 'recommendation_not_stored'} })
    .mockResolvedValueOnce({ status: 409, data: {detail: {code:'idempotency_conflict',reason:'payload_mismatch'}} });
  await submit();
  const retry = () => screen.findByRole('button', {name: retryLabel});
  expect(await retry()).toBeEnabled();
  expect(post).toHaveBeenCalledTimes(1);
  const [url, body, config] = post.mock.calls[0];
  expect(config?.headers?.['Idempotency-Key']).toMatch(/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i);
  expect(body).not.toHaveProperty('idempotencyKey');
  fireEvent.click(await retry());
  expect(await screen.findByText(/تعذّر حفظ التوصية/)).toBeVisible();
  expect(post).toHaveBeenCalledTimes(2);
  expect(post).toHaveBeenLastCalledWith(url, body, expect.objectContaining({
    headers: config?.headers, expectedAuthScope: '["tenant","17"]',
  }));
  fireEvent.click(await retry());
  expect(await screen.findByText(/تعارض الطلب مع محاولة سابقة/)).toBeVisible();
  expect(screen.queryByRole('button', {name: retryLabel})).toBeNull();
  expect(requestButton()).toBeDisabled();
  fireEvent.click(requestButton());
  expect(post).toHaveBeenCalledTimes(3);
  expect(post).toHaveBeenLastCalledWith(url, body, expect.objectContaining({
    headers: config?.headers, expectedAuthScope: '["tenant","17"]',
  }));
});

it.each(['input', 'field', 'season', 'session'])('expires the failed command after a change of %s', async change => {
  const { post, select, changeSeason } = setup();
  post.mockRejectedValueOnce(new Error('network lost')).mockResolvedValueOnce(answer('نتيجة الطلب الثاني', true));
  await submit();
  expect(await screen.findByRole('button', {name: retryLabel})).toBeVisible();
  if (change === 'input') fireEvent.change(screen.getByPlaceholderText('farm_01'), {target:{value:'farm_b'}});
  if (change === 'field') { select('B'); select('A'); }
  if (change === 'season') act(() => { changeSeason(); });
  if (change === 'session') act(() => { login('second'); });
  await waitFor(() => expect(screen.queryByRole('button', {name: retryLabel})).toBeNull());
  await submit();
  expect(await screen.findByText('نتيجة الطلب الثاني')).toBeVisible();
  const ids = post.mock.calls.map(([, ,config]) => config?.headers?.['Idempotency-Key']);
  expect(ids).toHaveLength(2);
  expect(ids[1]).toBeTruthy();
  expect(ids[1]).not.toEqual(ids[0]);
});
