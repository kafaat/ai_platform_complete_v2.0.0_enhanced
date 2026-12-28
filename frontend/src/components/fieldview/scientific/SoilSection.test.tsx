import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fetchSoilProfileHistory, fetchSoilProfileSnapshot } from '../../../services/api';
import { SoilSection } from './SoilSection';

const getDay = vi.hoisted(() => vi.fn(async (): Promise<{data:unknown}> => ({data:null})));
const session = vi.hoisted(() => vi.fn<() => [string,string,number] | null>(() => ['t','owner',1]));
vi.mock('../../../hooks/useAuth', () => ({useAuthSessionQueryIdentity: session}));
vi.mock('../../../services/api', () => ({
  fetchSoilProfileHistory: vi.fn(),
  kongApi: {get: getDay},
  fetchSoilProfileSnapshot: vi.fn(),
}));

const at = '2024-01-03T08:30:00Z';
const sample = {source_type:'laboratory',observed_at:at,analysed_at:at,accepted:true,
  value:2,unit:'dS/m',zone_id:'N'};
const ec = {alternatives:[sample],value:2, unit:'dS/m', selected_source:'laboratory', observed_at:at,
  evidence_class:'measured', verification_required:false};
const top = {depth_from_cm:0,depth_to_cm:10,properties:{ec,ec_1_5:{...ec,value:0.5,alternatives:[{...sample,value:0.5}]}}};
const profile = {
  field_id:'a', tenant_id:'t', profile_hash:'a'.repeat(64), contract_version:'soil-profile.v1',
  effective_at:at, data_available_at:at, evidence_level:'lab_verified', quality_gate:{passed:true},
  layers:[top,{depth_from_cm:35,depth_to_cm:60,properties:{}}],
  model_inputs:{rootable_depth_cm:55},
};
const reading = {recorded_at:at,unit_kind:'vwc_pct',unit_declared:true,soil_moisture_pct:0,
  quality_status:'accepted',calibration_id:'C1',depth_declared:true,depth_from_cm:15,depth_to_cm:25};
const props = {fieldId:'a',tenantId:'t',asOf:'2024-01-03',moisture:{field_id:'a',reading}};

function mount(snapshot:unknown, history:unknown[] = [], overrides = {}) {
  vi.mocked(fetchSoilProfileSnapshot).mockResolvedValue(snapshot);
  vi.mocked(fetchSoilProfileHistory).mockResolvedValue(history);
  const client = new QueryClient();
  return render(<SoilSection {...props} {...overrides} />, {
    wrapper:({children}) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}
afterEach(() => {cleanup();vi.clearAllMocks();});

describe('قطاع القمح', () => {
  it('draws real intervals with gaps and a distinct sensor band; preserves zero and extraction methods', async () => {
    getDay.mockResolvedValueOnce({data:{tenant_id:'t',field_id:'a',day:props.asOf,truncated:false,
      samples:[{...reading,device_id:'d',observation_id:'o',received_at:at}]}});
    mount(profile);
    const chart = await screen.findByRole('img',{name:/العمق بالسنتيمتر/});
    expect([...chart.querySelectorAll('rect')].map(r=>[r.getAttribute('y'),r.getAttribute('height')]))
      .toEqual([['20','30'],['125','75'],['65','30']]);
    expect(screen.getByText(/قراءة أرشيفية · رطوبة حجمية 0٪/)).toBeTruthy();
    expect(screen.getByText(/ECe 2 dS\/m.*EC 1:5 0.5 dS\/m/)).toBeTruthy();
    expect(screen.getByText(/55 سم/)).toBeTruthy();
  });

  it('preserves high salinity in another zone and withholds undated or unaccepted results', async () => {
    const alternatives = [sample,{...sample,zone_id:'S',value:14},{...sample,value:17,accepted:false},
      {...sample,value:19,observed_at:null},{...sample,value:23,analysed_at:'2024-01-04T00:00:00Z'}];
    mount({...profile,layers:[{...top,properties:{ec:{...ec,alternatives}}}]});
    expect(await screen.findByText(/ECe 2 dS\/m.*منطقة N.*ECe 14 dS\/m.*منطقة S/)).toBeTruthy();
    expect(screen.queryByText(/ECe (17|19|23) /)).toBeNull();
  });

  it('does not fetch profiles without the matching authenticated session', () => {
    session.mockReturnValueOnce(null).mockReturnValueOnce(['other','owner',1]);
    const {rerender} = mount(profile);
    rerender(<SoilSection {...props} />);
    expect(fetchSoilProfileSnapshot).not.toHaveBeenCalled();
    expect(fetchSoilProfileHistory).not.toHaveBeenCalled();
  });

  it('does not expose late-arriving or other-tenant observations when browsing history', async () => {
    const {rerender} = mount({...profile,data_available_at:'2024-01-04T00:00:00Z'},
      [{...profile,tenant_id:'other'},{...profile,field_id:'other'},{...profile,zone_id:'sector'},
        {...profile,profile_hash:'b'.repeat(64)}]);
    expect(await screen.findByText('b'.repeat(64))).toBeTruthy();
    expect(screen.queryByText('a'.repeat(64))).toBeNull();
    rerender(<SoilSection {...props} asOf="2024-01-02"/>);
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByText(/رطوبة حجمية/)).toBeNull();
  });

  it('rejects overlapping depth intervals rather than inventing a continuous profile', async () => {
    mount({...profile,layers:[top,top]});
    expect(await screen.findByText(/متداخلة/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });

  it.each([{quality_status:'suspect'},{unit_kind:'undeclared'},{calibration_id:null},
    {soil_moisture_pct:101},{soil_moisture_pct:true},{unit_declared:false}])('withholds invalid sensor metadata %j', async patch => {
    getDay.mockResolvedValueOnce({data:{tenant_id:'t',field_id:'a',day:props.asOf,truncated:false,
      samples:[{...reading,device_id:'d',observation_id:'o',received_at:at,...patch}]}});
    mount(null);
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(screen.queryByText(/رطوبة حجمية/)).toBeNull();
  });

  it('does not relabel sensor EC or wrong units as laboratory ECe', async () => {
    mount({...profile,layers:[{...top,properties:{ec:{...ec,selected_source:'sensor',alternatives:[]},bulk_ec:{...ec,unit:'mS/m'}}}]});
    expect(await screen.findByText('غير متاح')).toBeTruthy();
    expect(screen.queryByText(/ECe/)).toBeNull();
  });

  it('does not load or display data when the scope or selected day is invalid', () => {
    const {rerender} = mount(profile, [], {tenantId:''});
    rerender(<SoilSection {...props} asOf="2024-02-31"/>);
    expect(fetchSoilProfileSnapshot).not.toHaveBeenCalled();
    expect(fetchSoilProfileHistory).not.toHaveBeenCalled();
    expect(screen.queryByRole('region')).toBeNull();
  });
});

describe('رطوبة طبقات لقطة التربة', () => {
  const measured = {value:0.254,unit:'m³/m³',observed_at:at,source_id:'sensor-A',selected_source:'sensor',
    evidence_class:'measured',verification_required:false};
  const snapshot = {...profile,quality_gate:{passed:true,reasons:['soil_hydraulic_inputs_incomplete']},conflicts:[],
    layers:[
      {...top,properties:{soil_moisture:measured}},
      {depth_from_cm:10,depth_to_cm:30,properties:{}},
      {depth_from_cm:30,depth_to_cm:60,properties:{soil_moisture:{...measured,source_id:'sensor-B',unit:'available_pct',value:0}}},
    ]};

  it('keeps VWC and available water distinct, including zero, missing bands and observation time', async () => {
    mount(snapshot, [], {moisture:null});
    const table = await screen.findByRole('table',{name:/رطوبة الطبقات/});
    const rows = [...table.querySelectorAll('tbody tr')].map(r=>r.textContent);
    expect(rows[0]).toMatch(/0–10.*رطوبة حجمية 25.4٪.*sensor-A.*08:30:00/);
    expect(rows[1]).toMatch(/10–30.*بلا قراءة/);
    expect(rows[2]).toMatch(/30–60.*الماء المتاح 0٪.*sensor-B/);
    expect(table.querySelectorAll('meter')).toHaveLength(2);
  });

  it.each([{unit:'%'},{value:1.2},{value:false},{value:-0.1},{unit:'vwc_pct',value:101},
    {source_id:''},{selected_source:'model'},{verification_required:true},{evidence_class:'proxy'},
    {observed_at:'2024-01-03T08:30:01Z'},{observed_at:'2024-01-02T23:59:59Z'}])('drops ineligible layer %j', async patch => {
    mount({...snapshot,layers:[{...top,properties:{soil_moisture:{...measured,...patch}}},snapshot.layers[2]]});
    expect(await screen.findByText(/sensor-B/)).toBeTruthy();
    expect(screen.queryByText(/sensor-A/)).toBeNull();
  });

  it.each([{passed:false,reasons:[]},{passed:true},{passed:true,reasons:['soil_moisture_quality_not_accepted']},
    {passed:true,reasons:['soil_moisture_not_fresh']},{passed:true,reasons:['synthetic_selected_evidence']}])(
    'does not treat a gate passed by another property as moisture approval %j', async quality_gate=>{
      mount({...snapshot,quality_gate});
      expect(await screen.findByText(/حُجبت رطوبة الطبقات/)).toBeTruthy();
      expect(screen.queryByText(/sensor-[AB]/)).toBeNull();
    });

  it('withholds conflicted moisture', async () => {
    mount({...snapshot,conflicts:[{property:'soil_moisture'}]});
    expect(await screen.findByText(/حُجبت رطوبة الطبقات/)).toBeTruthy();
    expect(screen.queryByText(/sensor-[AB]/)).toBeNull();
  });

  it('rejects snapshots available before their measurements', async () => {
    mount({...snapshot,data_available_at:'2024-01-03T08:29:59Z'});
    expect(await screen.findByText(/لا لقطة متاحة/)).toBeTruthy();
  });

  it('does not carry profile readings to another day', async () => {
    const {rerender} = mount(snapshot);
    expect(await screen.findByText(/sensor-A/)).toBeTruthy();
    rerender(<SoilSection {...props} asOf="2024-01-04" />);
    expect(screen.queryByText(/sensor-[AB]/)).toBeNull();
  });
});

describe('سجل الأعماق', () => {
  const point = {...reading, device_id:'dev', observation_id:'p1', received_at:at};
  const day = {tenant_id:'t',field_id:'a',day:props.asOf,truncated:false,samples:[point]};
  function show(data: unknown) {
    getDay.mockResolvedValueOnce({data});
    mount(null, [], {moisture:null});
  }
  it.each([undefined,false,'true'])('omits unconfirmed depth %j from the graph and marker', async depth_declared => {
    getDay.mockResolvedValueOnce({data:{...day,samples:[{...point,depth_declared}]}});
    mount(profile);
    const chart = await screen.findByRole('img',{name:/العمق بالسنتيمتر/});
    expect(await screen.findByText(/لم يُوثّق عمقها/)).toBeTruthy();
    expect(chart.querySelectorAll('rect')).toHaveLength(2);
    expect(document.querySelector('circle')).toBeNull();
    expect(screen.queryByText(/قراءة أرشيفية/)).toBeNull();
  });
  it('keeps only confirmed samples in a mixed day', async () => {
    show({...day,samples:[point,{...point,observation_id:'p2',depth_declared:false,soil_moisture_pct:92}]});
    expect(await screen.findByText(/لم يُوثّق عمقها/)).toBeTruthy();
    expect(document.querySelectorAll('circle')).toHaveLength(1);
    expect(document.querySelector('circle')?.getAttribute('cy')).toBe('106');
  });
  it('separates devices, units and depths on one UTC scale and preserves zero', async () => {
    show({...day,truncated:true,samples:[point,
      {...point, observation_id:'p2',device_id:'second'},
      {...point, observation_id:'p3',depth_from_cm:40,depth_to_cm:60},
      {...point, observation_id:'p4',unit_kind:'available_pct'}]});
    expect(await screen.findByText(/سجل جزئي/)).toBeTruthy();
    expect(getDay).toHaveBeenCalledWith('/api/v1/fields/a/soil-moisture',
      expect.objectContaining({params:{day:props.asOf}}));
    const charts = screen.getAllByRole('img');
    expect(charts).toHaveLength(4);
    expect(charts[0].querySelector('circle')?.getAttribute('cy')).toBe('106');
    expect(screen.getAllByText('08:30:00.000')).toHaveLength(4);
  });
  it.each([{tenant_id:'x'},{field_id:'b'},{day:'2024-01-02'},{samples:null}])('rejects envelope %j', async patch => {
    show({...day,...patch});
    expect(await screen.findByText(/غير متاح لهذا النطاق/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
  it('does not reintroduce a superseded, flagged or late legacy observation', async () => {
    getDay.mockResolvedValueOnce({data:{...day,samples:[]}});
    mount(null,[],{moisture:{field_id:'a',reading:point}});
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(screen.queryByText(/رطوبة حجمية/)).toBeNull();
  });
  it('separates channels of a single device and depth', async () => {
    show({...day,samples:[{...point,channel_id:'A'},{...point,channel_id:'B',observation_id:'p2'}]});
    expect(await screen.findAllByRole('img')).toHaveLength(2);
  });
  it('withholds duplicate identifiers', async () => {
    show({...day,samples:[point,point]});
    expect(await screen.findByText(/تكرّر/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
  it.each([{tenant_id:'x'},{field_id:'b'},{received_at:'2024-01-04T00:00:00Z'},
    {received_at:'2024-01-03T08:29:00Z'},{device_id:' '},{calibration_id:''},{depth_to_cm:15},
    {unit_kind:'undeclared'},{quality_status:'rejected'},{soil_moisture_pct:false}])('rejects point %j', async patch => {
    show({...day,samples:[{...point,...patch}]});
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
});
