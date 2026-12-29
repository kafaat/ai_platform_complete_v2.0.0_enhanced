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
  quality_status:'accepted',calibration_id:'C1',depth_from_cm:15,depth_to_cm:25,depth_declared:true};
const props = {fieldId:'a',tenantId:'t',asOf:'2024-01-03'};
const point = {...reading, device_id:'dev', observation_id:'p1', received_at:at};
const day = {tenant_id:'t',field_id:'a',day:props.asOf,truncated:false,samples:[point]};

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
    getDay.mockResolvedValueOnce({data:day});
    mount(profile);
    const chart = await screen.findByRole('img', {name:/^العمق بالسنتيمتر/});
    expect([...chart.querySelectorAll('rect')].map(r=>[r.getAttribute('y'),r.getAttribute('height')]))
      .toEqual([['20','30'],['125','75'],['65','30']]);
    expect(screen.getByText(/قراءة أرشيفية · رطوبة حجمية 0٪/)).toBeTruthy();
    expect(screen.getByText(/ECe 2 dS\/m.*EC 1:5 0.5 dS\/m/)).toBeTruthy();
    expect(screen.getByText(/55 سم/)).toBeTruthy();
  });

  it('preserves high salinity in another zone and withholds undated or unaccepted results', async () => {
    const alternatives = [sample,{...sample,zone_id:'S',value:14},{...sample,value:17,accepted:false},
      {...sample,value:19,observed_at:null},{...sample,value:23,analysed_at:'2024-01-04T00:00:00Z'},{...sample,value:20,accepted:false}];
    mount({...profile,layers:[{...top,properties:{ec:{...ec,alternatives}}}]});
    expect(await screen.findByText(/ECe 2 dS\/m.*منطقة N.*ECe 14 dS\/m.*منطقة S/)).toBeTruthy();
    expect(screen.queryByText(/ECe (17|19|20|23) /)).toBeNull();
    // Withheld is said, with the highest value: a critical one is never dropped in silence.
    expect(screen.getByText(/حُجبت 4 .*لم تُعتمد، بلا تاريخ، بعد وقت اللقطة.*أعلاها 23 dS\/m/)).toBeTruthy();
  });

  it.each([
    [{accepted:false},/لم تُعتمد.*أعلاها 17 dS\/m/],
    [{observed_at:null},/بلا تاريخ.*أعلاها 17 dS\/m/],
    [{unit:'mS/m',value:1700},/وحدة أخرى.*أعلاها 1700 mS\/m/],
    [{observed_at:'2024-01-04T00:00:00Z'},/بعد وقت اللقطة.*أعلاها 17 dS\/m/],
    [{analysed_at:'2024-01-02T00:00:00Z'},/غير متسق.*أعلاها 17 dS\/m/],
    [{value:-1},/قيمة غير صالحة/],
  ])('says a critical sample is withheld beside an accepted low one %j', async (patch, said) => {
    const alternatives = [sample,{...sample,value:17,...patch}];
    mount({...profile,layers:[{...top,properties:{ec:{...ec,alternatives}}}]});
    expect(await screen.findByText(/ECe 2 dS\/m/)).toBeTruthy();
    expect(screen.getByText(said).textContent).toMatch(/حُجبت 1 .*يلزم التحقق/);
  });

  it('shows an accepted critical sample though the selected reading has no value', async () => {
    mount({...profile,layers:[{...top,properties:{ec:{...ec,value:null,alternatives:[{...sample,value:null},{...sample,value:14}]}}}]});
    expect(await screen.findByText(/ECe 14 dS\/m/)).toBeTruthy();
    expect(screen.getByText(/حُجبت 1 .*قيمة غير صالحة/)).toBeTruthy();
  });

  it('takes a sample that does not say it was accepted for one that was not', async () => {
    const {accepted: _accepted, ...unsaid} = {...sample,value:17};
    mount({...profile,layers:[{...top,properties:{ec:{...ec,alternatives:[sample,unsaid]}}}]});
    expect(await screen.findByText(/حُجبت 1 .*لم تُعتمد.*أعلاها 17 dS\/m/)).toBeTruthy();
    expect(screen.queryByText(/ECe 17/)).toBeNull();
  });

  const meter = {source_type:'field',observed_at:at,value:17,unit:'dS/m',accepted:true};
  it('names a critical field meter reading beside a low laboratory one', async () => {
    mount({...profile,layers:[{...top,properties:{ec:{...ec,alternatives:[sample,meter]}}}]});
    expect(await screen.findByText(/ECe 2 dS\/m/)).toBeTruthy();
    expect(screen.getByText(/حُجبت 1 .*ليست عينة مختبر.*أعلاها 17 dS\/m/)).toBeTruthy();
    expect(screen.queryByText(/ECe 17/)).toBeNull();
  });

  it('counts each field meter reading once, in a new snapshot and an old one', async () => {
    const selected = {...ec,selected_source:'field',value:2};
    const {observed_at: _at, unit: _unit, accepted: _accepted, ...bare} = meter;
    const layer = (alternatives: unknown[]) => ({...profile,layers:[{...top,properties:{ec:{...selected,alternatives}}}]});
    const {unmount} = mount(layer([{...meter,value:2},meter]));
    expect(await screen.findByText(/حُجبت 2 .*ليست عينة مختبر.*أعلاها 17 dS\/m/)).toBeTruthy();
    unmount();
    mount(layer([bare]));
    expect(await screen.findByText(/حُجبت 2 .*ليست عينة مختبر.*أعلاها 17 dS\/m/)).toBeTruthy();
  });

  it('keeps the selected laboratory value of a snapshot whose samples carry no date', async () => {
    mount({...profile,layers:[{...top,properties:{ec:{...ec,value:17,
      alternatives:[{source_type:'laboratory',value:2,unit:'dS/m'}]}}}]});
    expect(await screen.findByText(/حُجبت 2 .*بلا سجل عينة.*أعلاها 17 dS\/m/)).toBeTruthy();
  });

  it('says when a laboratory value has no sample record, and a sensor one no source', async () => {
    const layer = (properties: unknown) => ({...profile,layers:[{...top,properties}]});
    const {unmount} = mount(layer({ec:{...ec,value:9,alternatives:[]}}));
    expect(await screen.findByText(/حُجبت 1 .*بلا سجل عينة.*أعلاها 9 dS\/m/)).toBeTruthy();
    unmount();
    mount(layer({bulk_ec:{...ec,value:9,selected_source:null,alternatives:[]}}));
    expect(await screen.findByText(/حُجبت 1 .*بلا مصدر.*أعلاها 9 dS\/m/)).toBeTruthy();
  });

  it.each([[true,/EC كتلي 3 dS\/m · sensor .*يحتاج تحققًا/],[false,/EC كتلي 3 dS\/m · sensor · 2024-01-03\s*$/]])(
    'marks a bulk EC whose quality was not accepted (%s)', async (verification_required, said) => {
      mount({...profile,layers:[{...top,properties:{bulk_ec:{...ec,value:3,selected_source:'sensor',verification_required,alternatives:[]}}}]});
      expect(await screen.findByText(said)).toBeTruthy();
    });

  it('keeps a layer whose depth is not documented, and speaks of no line it did not draw', async () => {
    mount({...profile,layers:[top,{properties:{ec:{...ec,alternatives:[{...sample,value:14}]}}}]});
    expect(await screen.findByText(/غير موثق/)).toBeTruthy();
    const rows = [...screen.getByRole('table',{name:/الملوحة/}).querySelectorAll('tbody tr')].map(r=>r.textContent);
    expect(rows[1]).toMatch(/غير موثق.*ECe 14 dS/);
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.getByText(/55 سم/).textContent).not.toMatch(/الخط المتقطع/);
  });

  it('names the dashed line it drew', async () => {
    mount(profile);
    expect((await screen.findByText(/55 سم/)).textContent).toMatch(/الخط المتقطع/);
  });

  it.each([[undefined,true],[true,true],[false,false]])(
    'asks for a review of a conflict of another property unless it is told apart in time (%s)', async (simultaneous, asked) => {
      mount({...profile,conflicts:[{property:'ph',depth_from_cm:0,depth_to_cm:10,simultaneous}]});
      expect(await screen.findByText(/ECe 2 dS/)).toBeTruthy();
      expect(screen.queryByText(/للمراجعة فقط/) !== null).toBe(asked);
    });

  it('says nothing is withheld when nothing is', async () => {
    mount(profile);
    expect(await screen.findByText(/ECe 2 dS/)).toBeTruthy();
    expect(screen.queryByText(/حُجبت \d/)).toBeNull();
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
    const critical = {...ec,alternatives:[{...sample,value:14}]};
    mount({...profile,layers:[top,{depth_from_cm:0,depth_to_cm:30,properties:{ec:critical}}]});
    expect(await screen.findByText(/متداخلة/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
    // Only the drawing is refused: the critical accepted sample of the other band stays.
    const rows = [...screen.getByRole('table',{name:/الملوحة/}).querySelectorAll('tbody tr')].map(r=>r.textContent);
    expect(rows).toEqual([expect.stringMatching(/0–10.*ECe 2 dS/),expect.stringMatching(/0–30.*ECe 14 dS/)]);
  });

  it('heads the day with its newest eligible reading only', async () => {
    getDay.mockResolvedValueOnce({data:{...day,samples:[point,
      {...point,observation_id:'p2',recorded_at:'2024-01-03T09:00:00Z',received_at:'2024-01-03T09:01:00Z',soil_moisture_pct:12},
      {...point,observation_id:'p3',recorded_at:'2024-01-03T10:00:00Z',received_at:'2024-01-04T10:00:00Z',soil_moisture_pct:77}]}});
    mount(null);
    expect(await screen.findByText(/قراءة أرشيفية · رطوبة حجمية 12٪ · 15–25 سم · جهاز dev/)).toBeTruthy();
    expect(screen.queryByText(/77/)).toBeNull();
  });

  it('does not show the default depth of a device that named none', async () => {
    getDay.mockResolvedValueOnce({data:{...day,samples:[{...point,depth_declared:false}]}});
    mount(profile);
    expect(await screen.findByText(/رطوبة حجمية 0٪ · لم يصرّح الجهاز بعمقه/)).toBeTruthy();
    expect((await screen.findByRole('img', {name:/^العمق بالسنتيمتر/})).querySelectorAll('rect')).toHaveLength(2);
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
    mount(snapshot);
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

  it('withholds only the depth whose readings differ at one time', async () => {
    mount({...snapshot,conflicts:[{property:'soil_moisture',depth_from_cm:0,depth_to_cm:10,simultaneous:true}]});
    expect(await screen.findByText(/sensor-B/)).toBeTruthy();
    expect(screen.getByText(/قراءات مختلفة لهذا العمق/)).toBeTruthy();
    expect(screen.queryByText(/sensor-A/)).toBeNull();
  });

  it('withholds the band in dispute and not another that begins at the same depth', async () => {
    mount({...snapshot,layers:[snapshot.layers[0],{depth_from_cm:0,depth_to_cm:30,properties:{soil_moisture:{...measured,source_id:'sensor-C'}}}],
      conflicts:[{property:'soil_moisture',depth_from_cm:0,depth_to_cm:10,simultaneous:true}]});
    expect(await screen.findByText(/sensor-C/)).toBeTruthy();
    expect(screen.queryByText(/sensor-A/)).toBeNull();
  });

  it('does not take moisture that changed over time for a conflict', async () => {
    mount({...snapshot,conflicts:[{property:'soil_moisture',depth_from_cm:0,depth_to_cm:10,simultaneous:false}]});
    expect(await screen.findByText(/sensor-A/)).toBeTruthy();
    expect(screen.queryByText(/للمراجعة فقط/)).toBeNull();
  });

  it('says that the farm setting is why two sensors of one depth are not in dispute', async () => {
    const apart = {property:'soil_moisture',depth_from_cm:0,depth_to_cm:10,simultaneous:false};
    const {unmount} = mount({...snapshot,conflicts:[{...apart,accepted_difference:3}]});
    expect(await screen.findByText(/قراءة أخرى لهذا العمق .*إعداد المزرعة وقت اللقطة \(3 نقطة مئوية\)/)).toBeTruthy();
    expect(screen.queryAllByText(/إعداد المزرعة/)).toHaveLength(1);
    unmount();
    mount({...snapshot,conflicts:[apart]});
    await screen.findByText(/رطوبة الطبقات · قراءات اللقطة/);
    expect(screen.queryByText(/إعداد المزرعة/)).toBeNull();
  });

  it('tells a refused reading from a missing one, and says when the device named no depth', async () => {
    mount({...snapshot,layers:[
      {...top,properties:{soil_moisture:{...measured,uncertainty:{depth_declared:false}}}},
      {depth_from_cm:10,depth_to_cm:30,properties:{}},
      {depth_from_cm:30,depth_to_cm:60,properties:{soil_moisture:{...measured,unit:'%'}}}]});
    const table = await screen.findByRole('table',{name:/رطوبة الطبقات/});
    const rows = [...table.querySelectorAll('tbody tr')].map(r=>r.textContent);
    expect(rows[0]).toMatch(/قراءة أرشيفية.*sensor-A.*لم يصرّح الجهاز بعمقه كاملًا \(المخزَّن 0–10 سم\)/);
    expect(rows[1]).toMatch(/بلا قراءة$/);
    expect(rows[2]).toMatch(/غير مؤهلة/);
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
  function show(data: unknown) {
    getDay.mockResolvedValueOnce({data});
    mount(null);
  }
  it('separates devices, channels, units and depths on one UTC scale and preserves zero', async () => {
    show({...day,truncated:true,samples:[point,
      {...point, observation_id:'p2',device_id:'second'},
      {...point, observation_id:'p3',depth_from_cm:40,depth_to_cm:60},
      {...point, observation_id:'p4',unit_kind:'available_pct'},
      {...point, observation_id:'p5',channel_id:'b'},
      {...point, observation_id:'p6',zone_id:'N'},
      {...point, observation_id:'p7',calibration_id:'C2'}],accepted:600});
    expect((await screen.findByText(/سجل جزئي/)).textContent).toMatch(/أحدث 512 قراءة من 600\./);
    expect(getDay).toHaveBeenCalledWith('/api/v1/fields/a/soil-moisture',
      expect.objectContaining({params:{day:props.asOf}}));
    const charts = screen.getAllByRole('img');
    expect(charts).toHaveLength(7);
    expect(charts[0].querySelector('circle')?.getAttribute('cy')).toBe('106');
    expect(screen.getAllByText('08:30:00.000')).toHaveLength(7);
  });
  it.each([{tenant_id:'x'},{field_id:'b'},{day:'2024-01-02'},{samples:null}])('rejects envelope %j', async patch => {
    show({...day,...patch});
    expect(await screen.findByText(/غير متاح لهذا النطاق/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
  it('says how many readings of the day it leaves out, and why', async () => {
    show({...day,samples:[point,{...point,observation_id:'p2',soil_moisture_pct:140}],
      withheld:{undated:4,not_accepted:3,replaced:1,received_after_the_day:2,incomplete:0,other:'x'}});
    expect((await screen.findByText(/حُجبت قراءات من هذا اليوم/)).textContent).toBe(
      'حُجبت قراءات من هذا اليوم: 4 بلا وقت قياس من الجهاز، 3 لم تُعتمد جودتها، 1 صُحّحت بقراءة أخرى، 2 خُزّنت بعد نهاية اليوم، 1 بيانات غير متسقة.');
    expect(screen.getAllByRole('img')).toHaveLength(1);
  });
  it('does not call a day of unaccepted readings a day without any', async () => {
    show({...day,samples:[],withheld:{not_accepted:144}});
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(screen.getByText(/144 لم تُعتمد جودتها/)).toBeTruthy();
  });
  it('says nothing is left out when nothing is', async () => {
    show(day);
    expect(await screen.findByRole('img')).toBeTruthy();
    expect(screen.queryByText(/حُجبت قراءات/)).toBeNull();
  });
  it('does not draw a depth the device never named as a measured one', async () => {
    show({...day,samples:[point,{...point,observation_id:'p2',depth_declared:false}]});
    expect(await screen.findAllByRole('img')).toHaveLength(2);
    expect(screen.getAllByText(/لم يصرّح الجهاز بعمقه.*جهاز dev/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/^15–25 سم · /).length).toBeGreaterThan(0);
    expect(screen.queryByText(/سم .*لم يصرّح/)).toBeNull();
  });
  it.each([
    [0, 30, /لم يصرّح الجهاز بعمقه، والنطاق افتراضي/],
    [0, 60, /لم يصرّح الجهاز بعمقه كاملًا \(المخزَّن 0–60 سم\)/],
  ])('calls only the default band a default (%s-%s)', async (depth_from_cm, depth_to_cm, told) => {
    show({...day,samples:[{...point,depth_from_cm,depth_to_cm,depth_declared:false}]});
    expect((await screen.findAllByText(told)).length).toBeGreaterThan(0);
  });
  it.each([null, undefined])('does not call a depth measured when the record does not say who named it (%s)', async depth_declared => {
    getDay.mockResolvedValueOnce({data:{...day,samples:[{...point,depth_declared}]}});
    mount(profile);
    expect((await screen.findByText(/رطوبة حجمية 0٪/)).textContent).toMatch(/السجل لا يذكر هل صرّح الجهاز بعمقه/);
    expect(screen.queryByText(/^15–25 سم/)).toBeNull();
    expect(screen.getAllByText(/المخزَّن 15–25 سم/).length).toBeGreaterThan(0);
    expect((await screen.findByRole('img', {name:/^العمق بالسنتيمتر/})).querySelectorAll('rect')).toHaveLength(2);
  });
  it('accepts a device whose clock runs a little ahead of the server', async () => {
    show({...day,samples:[{...point,received_at:'2024-01-03T08:29:00Z'}]});
    expect(await screen.findByRole('img')).toBeTruthy();
  });
  it('shows today what the server has just stored, by a browser a little behind it', async () => {
    vi.useFakeTimers({toFake:['Date'],now:Date.parse(at)-30_000});
    try {
      show(day);
      expect(await screen.findByRole('img')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
  it('asks again for another day and never shows the first one under it', async () => {
    getDay.mockResolvedValueOnce({data:day});
    const {rerender} = mount(null);
    expect(await screen.findByRole('img')).toBeTruthy();
    getDay.mockResolvedValueOnce({data:{...day,day:'2024-01-02',samples:[]}});
    rerender(<SoilSection {...props} asOf="2024-01-02"/>);
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(getDay).toHaveBeenLastCalledWith('/api/v1/fields/a/soil-moisture',
      expect.objectContaining({params:{day:'2024-01-02'}}));
  });
  it('says the day could not be read', async () => {
    getDay.mockRejectedValueOnce(new Error('503'));
    mount(null);
    expect(await screen.findByText(/تعذّر تحميل سجل الأعماق/)).toBeTruthy();
    expect(screen.queryByText(/لا قراءة حساس/)).toBeNull();
    expect(screen.queryByText(/لا قياسات مؤهلة/)).toBeNull();
  });
  it('withholds duplicate identifiers', async () => {
    show({...day,samples:[point,point]});
    expect(await screen.findByText(/تكرّر/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
  it.each([{tenant_id:'x'},{field_id:'b'},{received_at:'2024-01-04T00:00:00Z'},
    {received_at:'2024-01-03T08:27:00Z'},{recorded_at:'2024-01-02T23:59:59Z'},{unit_declared:false},{device_id:' '},{channel_id:' '},{calibration_id:''},{depth_to_cm:15},
    {unit_kind:'undeclared'},{quality_status:'rejected'},{soil_moisture_pct:false}])('rejects point %j', async patch => {
    show({...day,samples:[{...point,...patch}]});
    expect(await screen.findByText(/لا قياسات مؤهلة/)).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
  });
});
