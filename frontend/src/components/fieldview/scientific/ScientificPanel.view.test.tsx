// @vitest-environment jsdom
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import {cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import type {SeasonSummary} from '../../../services/api';
import ScientificPanel from './ScientificPanel';

const mocks = vi.hoisted(() => ({replay:vi.fn(),water:vi.fn(),get:vi.fn()}));
vi.mock('../../../hooks/useAuth',() => ({useAuthSessionQueryIdentity:() => ['t','owner',1]}));
vi.mock('../../../hooks/useApi',() => ({useAgronomicReplay:mocks.replay,useFieldWaterEfficiency:mocks.water}));
vi.mock('../../../lib/featureFlags',() => ({isPageEnabled:() => true}));
vi.mock('../../../services/api',() => ({kongApi:{get:mocks.get}}));
vi.mock('./GrowthSection',() => ({GrowthSection:() => null}));
vi.mock('./SoilSection',() => ({SoilSection:() => null}));
vi.mock('./TerrainSection',() => ({TerrainSection:() => null}));

const utc = (back:number) => new Date(Date.now()-back*86_400_000).toISOString().slice(0,10);
const today = utc(0), sowing = utc(20);
const season = {tenant_id:'t',field_id:'f',season_id:'s',sowing_date:sowing,crops:['wheat'],status:'active'} as SeasonSummary;
const event = (date:string,label_ar:string) => ({date,label_ar,track_ar:'ري',track:'irrigation'});
const water = {data:undefined,isError:false,isPlaceholderData:false};

function open(change:Partial<SeasonSummary> = {}) {
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><ScientificPanel fieldId="f" tenantId="t" fieldName="حقل"
    seasons={[{...season,...change}]} phenology={null} nitrogen={null} moisture={null}/></QueryClientProvider>);
  const button = screen.queryByRole('button',{name:'مقطع القمح والتربة'});
  if (button) fireEvent.click(button);
  return button;
}
beforeEach(() => {
  mocks.water.mockReturnValue(water);
  mocks.replay.mockReturnValue({data:{tenant_id:'t',field_id:'f',
    events:[event(utc(1),'ري الأمس'),event(today,'ري اليوم')]}});
});
afterEach(() => {cleanup();vi.clearAllMocks();});

describe('wheat panel',() => {
  it('stays closed to a season of another tenant',() => {
    expect(open({tenant_id:'other'})).toBeNull();
    cleanup();
    expect(open()).toBeTruthy();
  });
  it('lists the events of the chosen day only',() => {
    open();
    expect(screen.getByText(/ري اليوم/)).toBeTruthy();
    expect(screen.queryByText(/ري الأمس/)).toBeNull();
    fireEvent.change(screen.getByLabelText(/يوم العرض/),{target:{value:utc(1)}});
    expect(screen.getByText(/ري الأمس/)).toBeTruthy();
    expect(screen.queryByText(/ري اليوم/)).toBeNull();
  });
  it('never shows a total whose reading failed',() => {
    const data = {field_id:'f',period:{from:sowing,to:utc(1)},efficiency:{irrigation_mm_total:120}};
    mocks.water.mockReturnValue({...water,data});
    open();
    expect(screen.getByText(/إجمالي الري المسجّل.*120 ملم/)).toBeTruthy();
    cleanup();
    mocks.water.mockReturnValue({...water,data,isError:true});
    open();
    expect(screen.getByText('لا إجمالي موثّق للأيام المكتملة.')).toBeTruthy();
  });
  it.each([{tenant_id:'other'},{field_id:'other'},{active_season:{...season,field_id:'other'}},
    {active_season:{...season,tenant_id:'other'}}])('refuses an advisor pack of another scope %#',async change => {
    mocks.get.mockResolvedValue({data:{tenant_id:'t',field_id:'f',active_season:season,ai_context_summary_ar:'ملخص الحقل',
      generated_at:new Date(Date.now()-1000).toISOString(),...change}});
    open();
    fireEvent.click(screen.getByRole('button',{name:'سياق المستشار الحالي'}));
    expect(await screen.findByText(/تعذّرت مطابقة أدلة المستشار/)).toBeTruthy();
    expect(screen.queryByText('ملخص الحقل')).toBeNull();
  });
  it('shows the pack of its own season',async () => {
    mocks.get.mockResolvedValue({data:{tenant_id:'t',field_id:'f',active_season:season,ai_context_summary_ar:'ملخص الحقل',
      generated_at:new Date(Date.now()-1000).toISOString()}});
    open();
    fireEvent.click(screen.getByRole('button',{name:'سياق المستشار الحالي'}));
    await waitFor(() => expect(screen.getByText('ملخص الحقل')).toBeTruthy());
  });
});
