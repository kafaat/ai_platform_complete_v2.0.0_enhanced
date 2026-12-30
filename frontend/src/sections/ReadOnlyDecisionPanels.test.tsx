import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, act } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api/client';
import { useAuthStore } from '../hooks/useAuth';
import IndicatorObservations from './IndicatorObservations';
import EconomicScenarioPanel from './EconomicScenarioPanel';
import ScenarioComparePage from './ScenarioComparePage';
import SpatialIndicatorsPage from './SpatialIndicatorsPage';

vi.mock('../components/FieldIndicatorMap', () => ({ default: () => null }));
vi.mock('../components/FieldSelector', () => ({ default: () => null }));
vi.mock('../services/api', () => ({ fetchFieldImageryAvailableDates: async () => [] }));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => ({ fieldId: 'A' }) }));
vi.mock('../hooks/useApi', () => ({
  useFieldPrescription: () => ({}),
  useIndicatorGrid: () => ({}),
  useIndicatorsCatalog: () => ({}),
  useSeasons: (field_id: string) => ({ data: [{field_id, season_id:'s', status:'active'}] }),
}));
beforeEach(() => {
  const user = { id: 17, email: 'farmer@example.test', role: 'owner', tenant_id: 'tenant' };
  useAuthStore.setState({ user, tenantId: 'tenant', token: 'example', isAuthenticated: true, isDemoMode: false });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
});

const row = {
  tenant_id: 'tenant', field_id: 'A', season_id: 's', indicator: { code: 'ndvi' },
  observation_ref: 'obs01', publication_status: 'published', acquired_at: '2024-03-04T00:00:00Z',
  summary: {kind:'continuous',mean:'0'}, observation_quality: {gate_status:'passed',field_coverage_ratio:'0.94'},
};
const evidence = {canonical:true, source:'indicators-service',field_id:'A',season_id:'s',observations:[row]};

function display(component: React.ReactNode) {
  const client = new QueryClient();
  const wrapped = (child: React.ReactNode) => <QueryClientProvider client={client}>{child}</QueryClientProvider>;
  const view = render(wrapped(component));
  fireEvent.click(screen.getByRole('button'));
  return (child: React.ReactNode) => view.rerender(wrapped(child));
}

it('distinguishes a measured zero, a withdrawn reading, and a missing observation', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({data:evidence,status:200})
    .mockResolvedValueOnce({data:{...evidence, entries:[{ ...row, publication_status:'withdrawn' }]},status:200})
    .mockResolvedValueOnce({data:{},status:424});
  const change = display(<IndicatorObservations fieldId="A" indicator="ndvi"/>);
  expect(await screen.findByText(/المتوسط 0/)).toHaveTextContent('94.0٪');
  expect(get).toHaveBeenCalledWith('/api/v1/fields/A/indicator-observations/observations',
    expect.objectContaining({params:{season_id:'s',indicators:'ndvi'}}));
  fireEvent.change(screen.getByRole('combobox'), {target:{value:'observation-timeline'}});
  expect(await screen.findByText(/لا توجد مشاهدة/)).toBeVisible();
  expect(get.mock.calls[1][0]).toContain('/observation-timeline');
  change(<IndicatorObservations fieldId="B" indicator="ndvi"/>);
  expect(await screen.findByText(/لا توجد مشاهدة/)).toBeVisible();
  expect(get).toHaveBeenCalledTimes(3);
});

it('suppresses a delayed field A response while B is denied', async () => {
  let finish!: () => void;
  const get = vi.spyOn(kongApi,'get').mockImplementationOnce(async () => {
    await new Promise<void>(resolve => { finish = resolve; });
    return {data:evidence,status:200};
  })
    .mockResolvedValueOnce({status:403,data:{}});
  const change = display(<IndicatorObservations fieldId="A" indicator="ndvi"/>);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  change(<IndicatorObservations fieldId="B" indicator="ndvi"/>);
  expect(await screen.findByRole('alert')).toHaveTextContent('صلاحية');
  await act(async () => { finish(); });
  expect(screen.queryByText(/المتوسط/)).toBeNull();
});

const type = (label: string, value: string) => fireEvent.change(screen.getByRole('textbox',{name:label}),{target:{value}});
const run = () => fireEvent.click(screen.getByRole('button',{name:'احسب فرق الهامش'}));

it('keeps missing costs null and reports gaps without a ranking', async () => {
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({data:{
    schema_version:'economic_scenario_comparison.v2', status:'not_evaluated', currency:'YER',
    baseline:{limitations:['crop_price_per_t_missing']}, alternatives:[{comparable:false}],
  }});
  display(<EconomicScenarioPanel />);
  type('رمز العملة','yer');
  type('الأساس · الري (م³/هـ)','٠');
  run();
  expect(await screen.findByRole('status')).toHaveTextContent('الأساس · سعر الطن');
  expect(post).toHaveBeenCalledWith('/api/v1/scenario/economics',
    expect.objectContaining({currency:'YER',baseline:expect.objectContaining({irrigation_m3_ha:0,crop_price_per_t:null})}),
    expect.objectContaining({expectedAuthScope:'["tenant","17"]'}));
  type('رمز العملة','USD');
  expect(screen.queryByRole('status')).toBeNull();
  type('الأساس · الري (م³/هـ)','invalid');
  run();
  expect(screen.getByRole('alert')).toBeVisible();
  expect(post).toHaveBeenCalledTimes(1);
});

it('shows the server delta, rejects another currency, and leaves the ledger untouched', async () => {
  const data = {schema_version:'economic_scenario_comparison.v2',status:'evaluated',currency:'YER',
    baseline:{status:'evaluated'},alternatives:[{status:'evaluated',comparable:true,margin_delta:0}]};
  const post = vi.spyOn(kongApi,'post').mockResolvedValue({data});
  display(<EconomicScenarioPanel />);
  type('رمز العملة','YER');
  for (const field of screen.getAllByRole('textbox', { name: /^(الأساس|البديل) ·/ })) fireEvent.change(field,{target:{value:'1'}});
  run();
  expect(await screen.findByRole('status')).toHaveTextContent('0 YER');
  type('رمز العملة','USD');
  run();
  expect(await screen.findByRole('alert')).toBeVisible();
  expect(screen.queryByRole('status')).toBeNull();
  expect(post.mock.calls.map(args => args[0])).toEqual(['/api/v1/scenario/economics','/api/v1/scenario/economics']);
});

it('rejects an evaluated result if mandatory prices were never supplied', async () => {
  vi.spyOn(kongApi, 'post').mockResolvedValueOnce({ data: {
    schema_version: 'economic_scenario_comparison.v2', status: 'evaluated', currency: 'YER',
    baseline: {status:'evaluated'}, alternatives: [{status:'evaluated', comparable:true, margin_delta:10}],
  }});
  display(<EconomicScenarioPanel />);
  type('رمز العملة', 'YER');
  run();
  expect(await screen.findByRole('alert')).toBeVisible();
  expect(screen.queryByRole('status')).toBeNull();
});

it('filters published timeline observations to one acquired day without falling back to latest', async () => {
  const later = { ...row, acquired_at: '2024-03-05T00:00:00Z', observation_ref: 'next', summary: {kind:'continuous', mean:0.2} };
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({data:evidence,status:200})
    .mockResolvedValueOnce({data:{...evidence, entries:[row,later]},status:200});
  display(<IndicatorObservations fieldId="A" indicator="ndvi"/>);
  expect(await screen.findByText(/المتوسط 0/)).toBeVisible();
  fireEvent.change(screen.getByRole('combobox'), {target:{value:'observation-timeline'}});
  const days = await screen.findByRole('combobox', {name:/تاريخ الالتقاط/});
  fireEvent.change(days, {target:{value:'2024-03-04'}});
  expect(screen.getByText(/المتوسط 0/)).toBeVisible();
  expect(screen.queryByText(/المتوسط 0.2/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
});

// Start from the real host pages. Leaving a client function behind while
// removing its screen entry point must break these method-and-path checks.
function host(role: string, page: React.ReactNode) {
  const user = useAuthStore.getState().user!;
  useAuthStore.setState({ user: { ...user, role } });
  render(<QueryClientProvider client={new QueryClient()}>{page}</QueryClientProvider>);
}

it('U04 connects the farmer’s spatial page to both GET views and handles access loss', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({data:evidence,status:200})
    .mockResolvedValueOnce({data:{},status:403});
  host('farmer', <SpatialIndicatorsPage />);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText(/مشاهدات المؤشر المنشورة/));
  expect(await screen.findByText(/المتوسط 0/)).toBeVisible();
  fireEvent.change(screen.getByLabelText(/نوع المشاهدة/), {target:{value:'observation-timeline'}});
  expect(await screen.findByText(/لا تملك صلاحية قراءة المشاهدات/)).toBeVisible();
  expect(screen.queryByText(/المتوسط 0/)).toBeNull();
  expect(get.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/fields/A/indicator-observations/observations',
    '/api/v1/fields/A/indicator-observations/observation-timeline',
  ]);
});

it('U11 connects the agronomist’s scenario page to the comparison POST and clears denied results', async () => {
  const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce({ data: {
    schema_version: 'economic_scenario_comparison.v2', status: 'evaluated', currency: 'YER',
    baseline: {status:'evaluated'}, alternatives: [{status:'evaluated', comparable:true, margin_delta:15}],
  }}).mockResolvedValueOnce({status:403, data:{}});
  host('agronomist', <ScenarioComparePage />);
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('مقارنة اقتصادية مستقلة'));
  type('رمز العملة', 'YER');
  for (const field of screen.getAllByRole('textbox', { name: /^(الأساس|البديل) ·/ })) fireEvent.change(field,{target:{value:'1'}});
  run();
  expect(await screen.findByText(/15 YER/)).toBeVisible();
  run();
  expect(await screen.findByRole('alert')).toHaveTextContent('صلاحية');
  expect(screen.queryByText(/15 YER/)).toBeNull();
  expect(post.mock.calls.map(([url]) => url)).toEqual(['/api/v1/scenario/economics', '/api/v1/scenario/economics']);
});

it('U11 keeps the economic comparison closed to a viewer without economic access', () => {
  const post = vi.spyOn(kongApi, 'post');
  host('viewer', <ScenarioComparePage />);
  expect(screen.queryByText('مقارنة اقتصادية مستقلة')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});
