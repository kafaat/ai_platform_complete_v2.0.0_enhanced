// F-U01: the mounted indicators screen (page id `hybrid-index`) shows the stored sim_* values of
// each field's season, and must also be where a permitted user can run the simulation that fills
// them. Runs the real hooks against a mocked network layer.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const api = vi.hoisted(() => ({ fetchSeasons: vi.fn(), simulateSeason: vi.fn() }));
vi.mock('@/services/api', async (orig) => {
  const real = await orig<typeof import('@/services/api')>();
  return { ...real, ...api };
});
vi.mock('@/hooks/useIndicators', () => ({
  useDashboardKPIs: () => ({
    data: { kpis: [], alerts: [], fields_summary: [{ field_id: 'fld_1', field_name: 'حقل القمح', crop: 'قمح' }] },
    isLoading: false, error: null, refetch: vi.fn(),
  }),
}));
vi.mock('recharts', () => {
  const Null = () => null;
  return {
    BarChart: Null, Bar: Null, XAxis: Null, YAxis: Null, CartesianGrid: Null,
    Tooltip: Null, ResponsiveContainer: Null, Cell: Null,
  };
});

import { useAuthStore } from '@/hooks/useAuth';
import { STORAGE_KEYS } from '@/lib/authStorage';
import { HybridIndexPage } from './HybridIndexPage';

const SEASON = {
  season_id: 'ssn_1', field_id: 'fld_1', crops: ['قمح'], cultivar: 'بحوث 13',
  irrigation_type: 'drip', seed_rate_kg_ha: null, land_leveling_date: null, plowing_date: null,
  sowing_date: '2026-10-10', season_end: null, stages: [], status: 'active', created_at: null,
  target_yield_kg_ha: null, plant_density: null, row_spacing_cm: null, seed_variety_source: null,
  maturity: null, tillage_type: null, actual_yield_kg_ha: null, notes_ar: null,
  sim_yield_kg_ha: null, sim_biomass_kg_ha: null, sim_gdd_total: null, sim_lai_max: null,
  sim_water_mm: null, sim_ran_at: null,
};
const RESULT = {
  season_id: 'ssn_1', crop: 'wheat', crop_recognized: true, days_simulated: 40,
  gdd_total: 612, gdd_to_maturity: 2100, maturity_reached: false, lai_max: 1.8,
  biomass_kg_ha: 2100, yield_kg_ha: 3000, yield_low_kg_ha: 2400, yield_high_kg_ha: 3600,
  yield_status: 'estimated', limitations: ['SIM_WINDOW_TRUNCATED'], water_need_mm: 180,
  water_supply_mm: null, water_stress_factor: null, confidence: 0.4,
  rationale_ar: 'نصّ الخادم', assumptions_ar: ['افتراض من الخادم'], warnings_ar: ['تحذير من الخادم'],
  sim_ran_at: '2026-11-22T10:00:00Z',
  estimate_disclaimer_ar: 'تنبيه التقدير كما عاد من الخادم',
  simulation_engine: 'rue-fao56', canonical_yield_engine: 'pcse_wofost',
  truncated: true, window_days_requested: 400, window_days_simulated: 40,
  manual_irrigation_used: false, observed_fapar_used: false, geometry_basis: 'current_boundary',
};

function renderPage(role: string) {
  // useSeasons reads only inside a signed-in session whose stored scope matches the store
  // (#1763), so the page is rendered as a real session, not a bare role.
  const user = { role, tenant_id: 't1', email: 'sim-user@example.test' };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, 't1');
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'sim-session');
  useAuthStore.setState({ user: user as never, tenantId: 't1', token: 'sim-session', isAuthenticated: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><HybridIndexPage /></QueryClientProvider>);
}
const runButton = async () => {
  // Wait for the season row before computing accessible names across the full page.
  // Repeated role scans during loading can starve the query's render in jsdom.
  await screen.findByLabelText(/تشغيل المحاكاة لموسم/);
  return screen.getByRole('button', { name: /تشغيل المحاكاة/ });
};
const queryRunButton = () => screen.queryByRole('button', { name: /تشغيل المحاكاة/ });

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  sessionStorage.clear();
  useAuthStore.setState({ user: null, tenantId: null, token: null, isAuthenticated: false });
});

describe('HybridIndexPage offers the season simulation run (F-U01)', () => {
  it('lets a manager open the run for the season in the row and states inputs and limits first', async () => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    renderPage('manager');
    fireEvent.click(await runButton());

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('2026-10-10')).toBeInTheDocument();
    expect(within(dialog).getByText(/بحوث 13/)).toBeInTheDocument();
    expect(within(dialog).getByText(/ليست توصية/)).toBeInTheDocument();
    expect(within(dialog).getByText(/يُحفَظ الناتج على الموسم/)).toBeInTheDocument();
    expect(within(dialog).getByText('نهاية الموسم').nextSibling).toHaveTextContent('غير مسجَّلة');
    expect(api.simulateSeason).not.toHaveBeenCalled();
  });

  it('posts the run for that season, shows what the server returned and refetches the seasons', async () => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockResolvedValue(RESULT);
    renderPage('owner');
    fireEvent.click(await runButton());
    const dialog = screen.getByRole('dialog');
    expect(api.fetchSeasons).toHaveBeenCalledTimes(1);

    fireEvent.click(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' }));

    await within(dialog).findByText('تنبيه التقدير كما عاد من الخادم');
    expect(api.simulateSeason).toHaveBeenCalledTimes(1);
    expect(api.simulateSeason.mock.calls[0][0]).toBe('ssn_1');
    expect(within(dialog).getByText('تحذير من الخادم')).toBeInTheDocument();
    expect(within(dialog).getByText(/SIM_WINDOW_TRUNCATED/)).toBeInTheDocument();
    expect(within(dialog).getByText(/40 من 400 مطلوبة \(النافذة قُصَّت\)/)).toBeInTheDocument();
    expect(within(dialog).getByText(/rue-fao56/)).toBeInTheDocument();
    await waitFor(() => expect(api.fetchSeasons).toHaveBeenCalledTimes(2));
    expect(api.fetchSeasons).toHaveBeenLastCalledWith(
      'fld_1',
      expect.objectContaining({ expectedAuthScope: JSON.stringify(['t1', 'sim-user@example.test']) }),
    );
  });

  it('labels the adequate-irrigation what-if as a scenario when irrigation is unrecorded', async () => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockResolvedValue({
      ...RESULT, yield_kg_ha: null, yield_low_kg_ha: null, yield_high_kg_ha: null,
      yield_status: 'unavailable_unknown_irrigation', limitations: ['IRRIGATION_SUPPLY_UNKNOWN'],
      confidence: 0, scenario_yield_kg_ha: 3000, scenario_basis: 'adequate_irrigation_assumed',
      rationale_ar: 'محاكاة 40 يوم: الإنتاج غير متاح (unavailable_unknown_irrigation). الثقة غير متاحة — تقدير نموذجي.',
    });
    renderPage('owner');
    fireEvent.click(await runButton());
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' }));

    await within(dialog).findByText(/سيناريو «لو كان الريّ كافياً»/);
    expect(within(dialog).getByText(/ليس تقديراً للموسم/)).toBeInTheDocument();
    // The simulation reads irrigation from the linked season record only, not the field's
    // operational water ledger: the hint must not tell an operator who logged irrigation
    // there that it is unrecorded.
    expect(within(dialog).getByText(/سجلّ الموسم المرتبط بالمحاكاة/)).toBeInTheDocument();
    expect(within(dialog).queryByText(/الريّ غير مسجَّل/)).toBeNull();
    expect(within(dialog).getByText('الإنتاج المُقدَّر (kg/ha)').parentElement).toHaveTextContent('غير متاح');
    // The stats line and the server rationale both state confidence; neither may say 0.
    expect(within(dialog).getByText(/الكتلة الحيويّة/)).toHaveTextContent('الثقة غير متاحة');
    expect(within(dialog).getByText(/محاكاة 40 يوم/)).toHaveTextContent('الثقة غير متاحة');
    // Both percent signs: a server rationale with a Latin "%" must not slip past the check.
    expect(within(dialog).queryByText(/الثقة\s*0\s*[٪%]/)).toBeNull();
  });

  it('drops the legacy «الثقة 0%» from an unavailable rue-fao56/1 rationale', async () => {
    // The frontend deploys before the backend; the /1 engine still writes «الثقة 0%» into the
    // rationale of an unavailable estimate.
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockResolvedValue({
      ...RESULT, yield_kg_ha: null, yield_low_kg_ha: null, yield_high_kg_ha: null,
      yield_status: 'unavailable_missing_precipitation', confidence: 0,
      rationale_ar: 'محاكاة 40 يوم: الإنتاج غير متاح. الثقة 0% — تقدير نموذجي (RUE/FAO-56)، عايِر ميدانيّاً.',
    });
    renderPage('owner');
    fireEvent.click(await runButton());
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' }));

    const rationale = await within(dialog).findByText(/محاكاة 40 يوم/);
    expect(rationale).toHaveTextContent('الثقة غير متاحة');
    expect(rationale).toHaveTextContent('عايِر ميدانيّاً');
    expect(within(dialog).queryByText(/الثقة\s*0\s*[٪%]/)).toBeNull();
  });

  it('shows an unavailable yield when the server has no GDD evidence', async () => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockResolvedValue({
      ...RESULT, gdd_total: 0, yield_kg_ha: null, yield_low_kg_ha: null, yield_high_kg_ha: null,
      yield_status: 'unavailable_missing_gdd', limitations: ['NO_GDD_EVIDENCE_NO_YIELD_ESTIMATE'],
    });
    renderPage('owner');
    fireEvent.click(await runButton());
    const dialog = within(screen.getByRole('dialog'));
    fireEvent.click(dialog.getByRole('button', { name: 'تشغيل المحاكاة' }));

    expect(await dialog.findByText(/unavailable_missing_gdd/)).toBeInTheDocument();
    expect(dialog.getByText('الإنتاج المُقدَّر (kg/ha)').parentElement).toHaveTextContent('غير متاح');
    expect(dialog.queryByText('0 – 0')).toBeNull();
    expect(api.simulateSeason).toHaveBeenCalledExactlyOnceWith('ssn_1');
  });

  it('keeps an available estimate\'s rationale as the server wrote it', async () => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockResolvedValue({ ...RESULT, rationale_ar: 'محاكاة 40 يوم: الثقة 40% — تقدير نموذجي.' });
    renderPage('owner');
    fireEvent.click(await runButton());
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' }));

    expect(await within(dialog).findByText(/محاكاة 40 يوم/)).toHaveTextContent('الثقة 40%');
  });

  it.each(['agronomist', 'worker', 'viewer', undefined])(
    'offers no run to role %s (the server grants field:edit to owner and manager only)',
    async (role) => {
      api.fetchSeasons.mockResolvedValue([SEASON]);
      renderPage(role as string);
      await screen.findByText('لم تُحاكَ بعد');
      expect(queryRunButton()).toBeNull();
      expect(api.simulateSeason).not.toHaveBeenCalled();
    },
  );

  it('offers no run for a field without a season', async () => {
    api.fetchSeasons.mockResolvedValue([]);
    renderPage('owner');
    await screen.findByText('لا موسم مُسجَّل');
    expect(queryRunButton()).toBeNull();
  });

  it.each([
    ['a text detail', { response: { status: 422, data: { detail: 'الموسم متعدد المحاصيل — رفض الخادم' } } }, /الموسم متعدد المحاصيل — رفض الخادم/],
    ['an object detail', { response: { status: 503, data: { detail: { message_ar: 'القاعدة غير متاحة' } } } }, /القاعدة غير متاحة/],
    ['a 403', { response: { status: 403, data: { detail: 'Permission denied: field:edit' } } }, /Permission denied: field:edit/],
  ])('shows a server refusal with %s as it came and no results', async (_n, error, text) => {
    api.fetchSeasons.mockResolvedValue([SEASON]);
    api.simulateSeason.mockRejectedValue(error);
    renderPage('manager');
    fireEvent.click(await runButton());
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' }));

    const alert = await within(dialog).findByRole('alert');
    expect(alert).toHaveTextContent(text);
    expect(alert).toHaveTextContent(/لا نتيجة تُعرَض/);
    expect(within(dialog).queryByText(/الإنتاج المُقدَّر/)).toBeNull();
    expect(within(dialog).getByRole('button', { name: 'تشغيل المحاكاة' })).toBeEnabled();
  });

  it('says that the numbers in the row are not of a running season, and of which year', async () => {
    api.fetchSeasons.mockResolvedValue([
      { ...SEASON, status: 'closed', sowing_date: '2024-10-10', sim_yield_kg_ha: 4000 },
    ]);
    renderPage('manager');
    expect(await screen.findByText('موسم سابق 2024')).toBeInTheDocument();
    cleanup();
    api.fetchSeasons.mockResolvedValue([
      { ...SEASON, status: 'closed', sowing_date: null, season_end: '2025-05-01' },
    ]);
    renderPage('manager');
    expect(await screen.findByText('موسم سابق 2025')).toBeInTheDocument();
    cleanup();
    api.fetchSeasons.mockResolvedValue([{ ...SEASON, status: 'planned', season_end: '2027-05-01' }]);
    renderPage('manager');
    expect(await screen.findByText('موسم مخطَّط 2026')).toBeInTheDocument();
    cleanup();
    api.fetchSeasons.mockResolvedValue([{ ...SEASON, sim_yield_kg_ha: 4000 }]);
    renderPage('manager');
    await runButton();
    expect(screen.queryByText(/موسم سابق|موسم مخطَّط/)).toBeNull();
  });
});
