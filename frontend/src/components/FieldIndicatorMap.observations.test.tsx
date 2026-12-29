import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import IndicatorObservations from './IndicatorObservations';

const get = vi.hoisted(() => vi.fn());
vi.mock('../services/api/client', () => ({ kongApi: { get } }));
vi.mock('../lib/authStorage', () => ({ getAuthScope: () => JSON.stringify(['t', 'u']) }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['t', 'u', 'manager', 1] }));

afterEach(() => { cleanup(); get.mockReset(); });

function mount() {
  const client = new QueryClient();
  const panel = (season: string) => (
    <QueryClientProvider client={client}>
      <IndicatorObservations fieldId="f" seasonId={season} />
    </QueryClientProvider>
  );
  const app = render(panel('s'));
  return (season: string) => app.rerender(panel(season));
}
function response(season = 's', code = 'ndvi', value = '0', publication = 'published') {
  const item = {
    field_id: 'f', tenant_id: 't', season_id: season, acquired_at: '2026-11-29T14:00:00Z',
    observation_ref: 'ref', indicator: { code }, publication_status: publication,
    summary: { kind: 'continuous', mean: value }, observation_quality: { gate_status: 'passed' },
  };
  return { data: { canonical: true, field_id: 'f', season_id: season, source: 'indicators-service',
    entries: [{ ...item, acquired_at: '2026-11-29T00:00:00Z' }], observations: [item] } };
}

it('cancels the old season and indicator and keeps the observed zero', async () => {
  let resolve!: (data: ReturnType<typeof response>) => void;
  get.mockResolvedValueOnce(response())
    .mockImplementationOnce(() => new Promise(done => { resolve = done; }))
    .mockResolvedValueOnce(response('s2', 'ndmi', '0.55'));
  const change = mount();
  await screen.findByText('0');
  change('s2');
  expect(screen.queryByText('0')).toBeNull();
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  fireEvent.change(screen.getByLabelText('المؤشر'), { target: { value: 'ndmi' } });
  await screen.findByText('0.55');
  expect(get.mock.calls[1][1].signal.aborted).toBe(true);
  resolve(response('s2', 'ndvi', '0.84'));
  expect(get.mock.calls[2][1].params).toEqual({ season_id: 's2', indicators: 'ndmi' });
  await screen.findByText('2026-11-29');
  expect(screen.queryByText('0.84')).toBeNull();
});

it('distinguishes missing, invalid, unavailable and restored measurements without stale data', async () => {
  get.mockResolvedValueOnce(response('s', 'ndvi', '0.81'));
  for (const status of [424, 404, 422, 503]) get.mockRejectedValueOnce({ response: { status } });
  get.mockResolvedValueOnce(response());
  mount();
  await screen.findByText('0.81');
  for (const text of [/قياس موثوق/, /غير موجود/, /غير صالح/, /خدمة المشاهدات/, /^0$/]) {
    fireEvent.click(screen.getByText('تحديث المشاهدات'));
    await screen.findByText(text);
    expect(screen.queryByText('0.81')).toBeNull();
  }
});

it('matches a UTC day to a precise capture but rejects the next UTC day', async () => {
  const valid = response('s', 'ndvi', '0.41');
  valid.data.observations[0].acquired_at = '2026-11-30T01:00:00+03:00';
  const next = response('s', 'ndvi', '0.52');
  next.data.observations[0].acquired_at = '2026-11-29T23:15:00-03:00';
  get.mockResolvedValueOnce(response()).mockResolvedValueOnce(response()).mockResolvedValueOnce(valid)
    .mockResolvedValueOnce(response()).mockResolvedValueOnce(next);
  mount();
  await screen.findByText('0');
  fireEvent.change(screen.getByLabelText('العرض'), { target: { value: 'observations' } });
  await screen.findByText('0.41');
  expect(screen.getByText('2026-11-29')).toBeTruthy();
  fireEvent.click(screen.getByText('تحديث المشاهدات'));
  await screen.findByText(/مطابقة للموسم/);
  expect(screen.queryByText('0.52')).toBeNull();
  expect(screen.queryByText('0.41')).toBeNull();
});

it('checks the timeline before displaying the latest observation and never revives withdrawals', async () => {
  get.mockResolvedValueOnce(response()).mockResolvedValueOnce(response())
    .mockResolvedValueOnce(response('s', 'ndvi', '0.2', 'withdrawn'));
  mount();
  await screen.findByText('0');
  fireEvent.change(screen.getByLabelText('العرض'), { target: { value: 'observations' } });
  await screen.findByText('غير منشورة');
  expect(get.mock.calls[2][0]).toBe('/api/v1/fields/f/indicator-observations/observations');
  expect(screen.queryByText('0.2')).toBeNull();
  expect(screen.queryByText('0')).toBeNull();
});

it('blocks crossed scope, unreadable dates and latest imagery from outside the season', async () => {
  const older = response();
  older.data.observations[0].acquired_at = '2025-01-01T10:00:00Z';
  get.mockResolvedValueOnce(response('other'))
    .mockResolvedValueOnce({ data: { ...response().data, unreadable_dates: ['2026-11-30'] } })
    .mockResolvedValueOnce(response()).mockResolvedValueOnce(older);
  mount();
  await screen.findByText(/خدمة المشاهدات/);
  fireEvent.click(screen.getByText('تحديث المشاهدات'));
  await screen.findByText(/تواريخ تعذرت/);
  fireEvent.change(screen.getByLabelText('العرض'), { target: { value: 'observations' } });
  await screen.findByText(/مطابقة للموسم/);
  expect(screen.queryByText('0')).toBeNull();
});
