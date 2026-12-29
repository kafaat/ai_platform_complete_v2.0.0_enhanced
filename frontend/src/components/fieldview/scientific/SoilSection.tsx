import type { ReactNode } from 'react';
import { useAuthSessionQueryIdentity } from '../../../hooks/useAuth';
import { useQuery } from '@tanstack/react-query';
import { kongApi, fetchSoilProfileHistory, fetchSoilProfileSnapshot } from '../../../services/api';
import { buildSoilWorkspaceSummary } from '../../../lib/soilWorkspace';

type Props = {fieldId: string; tenantId: string; asOf: string};
type Row = Record<string, unknown>;
type Band = {top: number; bottom: number};
// shared/contracts/soil/moisture_policy.py: SOIL_MOISTURE_SENSOR_TTL_S
const SENSOR_TTL_MS = 4 * 3_600_000;
// shared/contracts/soil/observation.py: OBSERVATION_CLOCK_SKEW_TOLERANCE_S
const CLOCK_SKEW_MS = 120_000;
// shared/contracts/soil/observation.py: the band of a reading that names none. One that names a
// single bound is stored with the other's default, and is not itself the default.
const undeclaredDepth = (band: {top: number; bottom: number}) => band.top === 0 && band.bottom === 30
  ? 'لم يصرّح الجهاز بعمقه، والنطاق افتراضي'
  : `لم يصرّح الجهاز بعمقه كاملًا (المخزَّن ${band.top}–${band.bottom} سم)`;
// Readings stored before the platform recorded who named the depth.
const UNSTATED_DEPTH = 'السجل لا يذكر هل صرّح الجهاز بعمقه';
const record = (v: unknown): Row => v && typeof v === 'object' && !Array.isArray(v) ? v as Row : {};
const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const present = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const time = (v: unknown) => present(v) && /^\d{4}-\d\d-\d\dT.*(Z|[+-]\d\d:\d\d)$/.test(v) &&
  new Date(Date.parse(v.slice(0, 10))).toJSON()?.slice(0, 10) === v.slice(0, 10) ? Date.parse(v) : NaN;

function depths(row: Row): Band | null {
  const {depth_from_cm: top, depth_to_cm: bottom} = row;
  return finite(top) && finite(bottom) && top >= 0 && bottom > top ? {top, bottom} : null;
}

// A snapshot must have been available, not merely effective, by the selected UTC day.
function selectProfile(payloads: unknown[], scope: Props, until: number) {
  return payloads.map(record).filter(p =>
    p.contract_version === 'soil-profile.v1' && p.tenant_id === scope.tenantId &&
    p.field_id === scope.fieldId && p.zone_id == null &&
    time(p.effective_at) <= time(p.data_available_at) && time(p.data_available_at) <= until &&
    typeof p.profile_hash === 'string' && /^[a-f0-9]{64}$/.test(p.profile_hash))
    .sort((a,b) => time(b.effective_at) - time(a.effective_at) ||
      time(b.data_available_at) - time(a.data_available_at))[0];
}

// The newest reading the day itself shows, so the headline can never tell of a replaced or late one.
function headline(r: Row | null, now: number) {
  if (!r) return {note:'لا قراءة حساس مؤهلة لليوم المختار.', band:null};
  const at = time(r.recorded_at);
  const label = r.unit_kind === 'vwc_pct' ? 'رطوبة حجمية' : 'نسبة الماء المتاح';
  // The stored band of a device that named no depth is the contract's default, not where it stands.
  const band = r.depth_declared === true ? depths(r) : null;
  const depth = band ? `${band.top}–${band.bottom} سم` : r.depth_declared === false ? 'لم يصرّح الجهاز بعمقه' : UNSTATED_DEPTH;
  const archive = now - at > SENSOR_TTL_MS ? 'قراءة أرشيفية · ' : '';
  return {band, note:`${archive}${label} ${r.soil_moisture_pct}٪ · ${depth} · جهاز ${r.device_id} · معرّف المعايرة ${r.calibration_id} · ${new Date(at).toISOString()}`};
}

const methods = [
  ['ec','ECe'], ['ec_1_1','EC 1:1'], ['ec_1_2_5','EC 1:2.5'], ['ec_1_5','EC 1:5'],
  ['ec_unspecified','EC طريقة مجهولة'], ['bulk_ec','EC كتلي'], ['pore_water_ec','EC ماء المسام'],
] as const;

type Reading = {text: string} | {refused: string; value?: number; unit?: string};

/** Why a stored salinity reading is not shown as one, or its text. */
function salinityReading(label: string, r: Row, until: number): Reading {
  const lab = r.source_type === 'laboratory';
  const at = time(r.observed_at);
  const analysed = time(r.analysed_at);
  const measured = finite(r.value) && r.value >= 0;
  const refused = !measured ? 'قيمة غير صالحة' :
    r.unit !== 'dS/m' ? 'وحدة أخرى' :
    r.accepted === false ? 'لم تُعتمد' :
    Number.isNaN(at) ? 'بلا تاريخ' :
    at > until || analysed > until ? 'بعد وقت اللقطة' :
    lab && r.analysed_at != null && !(at <= analysed) ? 'تاريخ التحليل غير متسق' : null;
  if (refused) return measured ? {refused, value:r.value as number, unit:present(r.unit) ? r.unit : 'بلا وحدة'} : {refused};
  const day = new Date(at).toISOString().slice(0,10);
  const origin = lab ? `مختبر · منطقة ${present(r.zone_id) ? r.zone_id : 'غير محددة'} · ${day}` :
    `${r.source_type} · ${day}${r.review ? ' · يحتاج تحققًا' : ''}`;
  return {text:`${label} ${r.value} dS/m · ${origin}`};
}

function salinity(properties: Row, until: number) {
  const readings = methods.flatMap(([key, label]) => {
    const p = record(properties[key]);
    const listed = (Array.isArray(p.alternatives) ? p.alternatives : []).map(record);
    if (p.value == null && !listed.length) return [];
    const own = {...p, source_type:p.selected_source,
      review:p.verification_required !== false || p.evidence_class !== 'measured'};
    if (key === 'bulk_ec' || key === 'pore_water_ec') {
      return [present(p.selected_source) ? salinityReading(label, own, until) :
        {refused:'بلا مصدر', value:finite(p.value) ? p.value : undefined, unit:String(p.unit ?? 'بلا وحدة')}];
    }
    // The composer stores every lab sample (including the selected one) in
    // alternatives. The enclosing field snapshot is not the sample location.
    // A snapshot of before it dated them lists the others without the selected one.
    const isLab = (s: Row) => s.source_type === 'laboratory';
    const samples = listed.filter(isLab);
    const others = listed.filter(s => !isLab(s));
    if (p.value != null && p.selected_source !== 'laboratory' && !others.some(s => 'observed_at' in s)) others.push(p);
    return [
      ...samples.map(s => salinityReading(label, {...s, accepted:s.accepted === true}, until)),
      ...others.map(s => ({refused:'ليست عينة مختبر', value:finite(s.value) ? s.value : undefined,
        unit:String(s.unit ?? p.unit ?? 'بلا وحدة')})),
      ...(p.value != null && p.selected_source === 'laboratory' && !samples.some(s => 'observed_at' in s) ?
        [{refused:'بلا سجل عينة', value:finite(p.value) ? p.value : undefined, unit:String(p.unit ?? 'بلا وحدة')}] : []),
    ];
  });
  const shown = readings.flatMap(r => 'text' in r ? [r.text] : []);
  const refused = readings.flatMap(r => 'refused' in r ? [r] : []);
  // Two units are not compared: the highest is named in each.
  const highest = new Map<string, number>();
  for (const {value, unit} of refused) {
    if (value != null && unit) highest.set(unit, Math.max(value, highest.get(unit) ?? value));
  }
  const withheld = refused.length ? `حُجبت ${refused.length} من قراءات الملوحة (${
    [...new Set(refused.map(r => r.refused))].join('، ')})${highest.size ? ` · أعلاها ${
    [...highest].map(([unit, value]) => `${value} ${unit}`).join('، ')}` : ''} · يلزم التحقق منها` : null;
  return {shown, withheld};
}

const WITHHELD: Record<string, string> = {
  not_accepted:'لم تُعتمد جودتها', replaced:'صُحّحت بقراءة أخرى', undated:'بلا وقت قياس من الجهاز', received_after_the_day:'خُزّنت بعد نهاية اليوم',
  incomplete:'بلا وحدة أو جهاز أو معايرة أو قيمة صالحة', inconsistent:'بيانات غير متسقة',
};

function daySeries(scope: Props, data: unknown, until: number, start: number): {latest: Row | null; view: ReactNode} {
  const payload = record(data);
  if (payload.tenant_id !== scope.tenantId || payload.field_id !== scope.fieldId ||
    payload.day !== scope.asOf || !Array.isArray(payload.samples) || payload.samples.length > 512 ||
    typeof payload.truncated !== 'boolean') {
    return {latest:null, view:<p role="status">سجل الأعماق غير متاح لهذا النطاق.</p>};
  }
  const withheld = new Map(Object.entries(record(payload.withheld)).filter((e): e is [string, number] => finite(e[1]) && e[1] > 0));
  let latest: Row | null = null;
  const seen = new Set<string>();
  const series = new Map<string, {label: string; points: {at: number; value: number; id: string}[]}>();
  for (const raw of payload.samples) {
    const row = record(raw);
    const at = time(row.recorded_at);
    const received = time(row.received_at);
    const id = row.observation_id;
    const value = row.soil_moisture_pct;
    const band = depths(row);
    const unit = row.unit_kind === 'vwc_pct' ? 'رطوبة حجمية' :
      row.unit_kind === 'available_pct' ? 'نسبة الماء المتاح' : null;
    if (!band || !unit || !present(id) || !present(row.device_id) || !present(row.calibration_id) ||
      row.quality_status !== 'accepted' || row.unit_declared !== true ||
      !finite(value) || value < 0 || value > 100 || !(start <= at && at <= until && at <= received + CLOCK_SKEW_MS && received <= until) ||
      (row.zone_id != null && !present(row.zone_id)) || (row.channel_id != null && !present(row.channel_id)) ||
      (row.tenant_id != null && row.tenant_id !== scope.tenantId) ||
      (row.field_id != null && row.field_id !== scope.fieldId)) {
      withheld.set('inconsistent', (withheld.get('inconsistent') ?? 0) + 1);
      continue;
    }
    if (seen.has(id)) return {latest:null, view:<p role="status">تكرّر معرّف قياس. حُجب سجل الأعماق للمراجعة.</p>};
    seen.add(id);
    if (!latest || at > time(latest.recorded_at)) latest = row;
    const declared = typeof row.depth_declared === 'boolean' ? row.depth_declared : null;
    const key = JSON.stringify([band.top, band.bottom, declared, row.device_id, row.channel_id, row.zone_id, unit, row.calibration_id]);
    const label = `${declared ? `${band.top}–${band.bottom} سم` :
      declared === false ? undeclaredDepth(band) : `${UNSTATED_DEPTH} (المخزَّن ${band.top}–${band.bottom} سم)`} · ${unit} ٪ · جهاز ${row.device_id} · قناة ${row.channel_id ?? 'غير محددة'} · منطقة ${row.zone_id ?? 'غير محددة'} · معايرة ${row.calibration_id}`;
    if (!series.has(key)) series.set(key, {label,points:[]});
    const group = series.get(key)!;
    group.points.push({at,value,id});
  }
  return {latest, view:<div>
    <h5>قياسات الأعماق · {scope.asOf} UTC</h5>
    {payload.truncated && <p role="status">سجل جزئي · اقتصر العرض على أحدث 512 قراءة{finite(payload.accepted) && ` من ${payload.accepted}`}.</p>}
    {withheld.size > 0 && <p role="status">حُجبت قراءات من هذا اليوم: {
      [...withheld].map(([why, count]) => `${count} ${WITHHELD[why] ?? why}`).join('، ')}.</p>}
    {!series.size ? <p>لا قياسات مؤهلة للأعماق في هذا اليوم.</p> :
      <p>كل نقطة قراءة منفردة. الفراغ بلا قياس. معرّف المعايرة لا يثبت صحتها الفيزيائية.</p>}
    {Array.from(series, ([key,{label,points}]) => <div key={key} style={{breakInside:'avoid'}}>
      <strong>{label}</strong>
      <svg viewBox="0 0 320 132" direction="ltr" role="img" aria-label={label + ' حسب الساعة العالمية'}
        style={{width:'100%',maxWidth:600}}>
        {[0,50,100].map(v => <g key={v}>
          <text x="26" y={110-v*.94} textAnchor="end" fontSize="10" fill="currentColor">{v}</text>
          <path d={`M32 ${106-v*.94}h276`} stroke="currentColor" opacity=".3"/>
        </g>)}
        {[0,6,12,18,24].map(h => <text key={h} x={32+276*h/24} y="124" textAnchor="middle"
          fontSize="10" fill="currentColor">{h}</text>)}
        {points.map(p => <circle key={p.id} cx={32+276*(p.at-start)/86400000} cy={106-p.value*.94}
          r="3" fill="#1484aa"><title>{new Date(p.at).toISOString()} · {p.value}٪</title></circle>)}
      </svg>
      <details>
        <summary>جدول القراءات ({points.length})</summary>
        <table style={{width:'100%'}}><caption>{label}</caption>
          <thead><tr><th scope="col">UTC</th><th scope="col">٪</th><th scope="col">معرّف القياس</th></tr></thead>
          <tbody>{points.map(p => <tr key={p.id}><th scope="row"><bdi>{new Date(p.at).toISOString().slice(11,23)}</bdi></th>
            <td>{p.value}</td><td><bdi>{p.id}</bdi></td></tr>)}</tbody>
        </table>
      </details>
    </div>)}
  </div>};
}

export function SoilSection(props: Props) {
  const {tenantId, fieldId, asOf} = props;
  const session = useAuthSessionQueryIdentity();
  const start = time(asOf + 'T00:00:00Z');
  const now = Date.now();
  const enabled = session?.[0] === tenantId && !!tenantId.trim() && !!fieldId.trim() && start <= now;
  const options = {enabled, staleTime: 300_000, retry: false};
  const current = useQuery({...options, queryKey:['scientific','soil',session,fieldId],
    queryFn: () => fetchSoilProfileSnapshot(fieldId)});
  const history = useQuery({...options, queryKey:['scientific','soil-history',session,fieldId],
    queryFn: () => fetchSoilProfileHistory(fieldId)});
  const daily = useQuery({...options, refetchInterval: asOf === new Date(now).toISOString().slice(0,10) && 60_000,
    queryKey:['scientific','moisture-day',session,fieldId,asOf],
    queryFn: async ({signal}) => (await kongApi.get('/api/v1/fields/' + encodeURIComponent(fieldId) +
      '/soil-moisture', {params:{day:asOf}, signal})).data ?? null});
  if (!enabled) return null;
  const until = Math.min(now, start + 86_400_000 - 1);
  const rows = Array.isArray(history.data) && !history.isError ? history.data : [];
  const profile = selectProfile([current.isError ? null : current.data, ...rows], props, until);
  // The server judged the day by its own clock; this browser's may be a little behind it.
  const day = daySeries(props, daily.isError ? null : daily.data, Math.min(now + CLOCK_SKEW_MS, start + 86_400_000 - 1), start);
  const moisture = headline(day.latest, now);
  return (
    <section aria-label="قطاع التربة" style={{overflowWrap:'anywhere'}}>
      <h4>التربة والماء · {asOf} UTC</h4>
      {!daily.isError && !daily.isLoading && <p>{moisture.note}</p>}
      <small>القراءة تخص وقت تسجيلها. لا تحدد وحدها جبهة البلل أو جرعة الري.</small>
      {daily.isError ? <p role="status">تعذّر تحميل سجل الأعماق.</p> :
        daily.isLoading ? <p>جارٍ تحميل قياسات الأعماق…</p> :
          day.view}
      {(current.isError || history.isError) && <p role="status">تعذّرت قراءة جزء من سجل التربة.</p>}
      {current.isLoading || history.isLoading ? <p>جارٍ تحميل الطبقات…</p> :
        profile ? <Profile profile={profile} sensorBand={moisture.band} asOf={asOf} now={now} /> :
          <p>لا لقطة متاحة لهذا الحقل حتى اليوم المختار ضمن السجل المسترجع.</p>}
    </section>
  );
}

type Layer = {band: Band | null; properties: Row};
const depthLabel = (band: Band | null) => band ? `${band.top}–${band.bottom}` : 'غير موثق';

function layerMoisture(p: Row, effective: number, asOf: string) {
  const at = time(p.observed_at);
  if (p.selected_source !== 'sensor' || p.evidence_class !== 'measured' || p.verification_required !== false
    || !present(p.source_id) || !finite(p.value) || !(at <= effective)
    || new Date(at).toISOString().slice(0,10) !== asOf) return null;
  // Unlike the field telemetry endpoint, soil-profile.v1 preserves the original units.
  const fractional = p.unit === 'm3/m3' || p.unit === 'm³/m³';
  const label = fractional || p.unit === 'vwc_pct' ? 'رطوبة حجمية' :
    p.unit === 'available_pct' ? 'نسبة الماء المتاح' : null;
  const pct = fractional ? p.value * 100 : p.value;
  if (!label || pct < 0 || pct > 100) return null;
  return {pct, label, source:p.source_id, at,
    depthDeclared:record(p.uncertainty).depth_declared !== false};
}

const MOISTURE_REASONS: Record<string, string> = {
  soil_moisture_quality_not_accepted:'قراءة غير معايرة أو لم تُعتمد',
  soil_moisture_not_fresh:'قراءة قديمة وقت اللقطة',
  synthetic_selected_evidence:'بيانات اصطناعية',
};

/** The composer lists any two different values of one depth, whenever they were taken, and says
 * which of them disagree now. A snapshot that doesn't say is taken for a disagreement. */
const isConflict = (c: unknown) => record(c).simultaneous !== false;

function MoistureLayers({profile,layers,asOf,now}: {profile: Row; layers: Layer[]; asOf: string; now: number}) {
  if (!layers.some(l => l.properties.soil_moisture != null)) return null;
  // A different property can pass the global gate. The composer supplies moisture
  // disqualifications at profile level, without saying which band failed.
  const gate = record(profile.quality_gate);
  const reasons: unknown[] = Array.isArray(gate.reasons) ? gate.reasons : [null];
  const conflicts: unknown[] = Array.isArray(profile.conflicts) ? profile.conflicts : [null];
  const between = conflicts.filter(c => record(c).property === 'soil_moisture' && isConflict(c)).map(c => depths(record(c)));
  // Two readings that do differ, and the farm's own setting is why they are not in dispute.
  const accepted = conflicts.map(record).filter(c => c.property === 'soil_moisture' && !isConflict(c)
    && finite(c.accepted_difference)).map(c => ({band:depths(c), points:c.accepted_difference}));
  const withheld = [...new Set([
    ...(gate.passed !== true || reasons.some(r => !present(r)) || conflicts.some(c => !present(record(c).property))
      ? ['نقص دليل الجودة'] : []),
    ...reasons.filter(present).filter(r => r.startsWith('soil_moisture_') || r === 'synthetic_selected_evidence')
      .map(r => MOISTURE_REASONS[r] ?? r),
    ...(between.includes(null) ? ['تعارض القراءات'] : []),
  ])];
  if (withheld.length) return <p>حُجبت رطوبة الطبقات: {withheld.join('، ')}.</p>;
  const effective = time(profile.effective_at);
  return <>
    <table style={{width:'100%',textAlign:'start',fontSize:'0.9em'}}>
      <caption>رطوبة الطبقات · قراءات اللقطة ليوم {asOf} UTC</caption>
      <thead><tr><th scope="col">العمق سم</th><th scope="col">نوع النسبة والجهاز ووقت القياس</th></tr></thead>
      <tbody>{layers.map(({band,properties}, i) => {
        const reading = layerMoisture(record(properties.soil_moisture),effective,asOf);
        const within = accepted.find(a => a.band?.top === band?.top && a.band?.bottom === band?.bottom);
        const disputed = between.some(b => b?.top === band?.top && b?.bottom === band?.bottom);
        return <tr key={i}>
          <th scope="row"><bdi>{depthLabel(band)}</bdi></th>
          <td>{properties.soil_moisture == null ? 'بلا قراءة' :
            disputed ? 'حُجبت: قراءات مختلفة لهذا العمق، يلزم التحقق منها' :
            !reading ? 'قراءة غير مؤهلة للعرض' : <>
            {now - reading.at > SENSOR_TTL_MS && 'قراءة أرشيفية · '}
            {reading.label} {Number(reading.pct.toFixed(3))}٪ · <bdi>{reading.source}</bdi> · <bdi>{new Date(reading.at).toISOString()}</bdi>
            {within && ` · قراءة أخرى لهذا العمق تختلف ضمن الفرق المقبول في إعداد المزرعة وقت اللقطة (${within.points} نقطة مئوية)`}
            {!reading.depthDeclared && ` · ${band ? undeclaredDepth(band) : 'لم يصرّح الجهاز بعمقه'}`}
            <meter min={0} max={100} value={reading.pct} aria-label={reading.label} style={{width:'100%'}}/>
          </>}</td>
        </tr>;
      })}</tbody>
    </table>
    <small>سجل وصفي بلا إثبات معايرة أو تزامن بين الأعماق. لا تُقارن الرطوبة الحجمية بنسبة الماء المتاح.</small>
  </>;
}

function Drawing({bands, root, sensorBand}: {bands: Band[]; root: number | null; sensorBand: Band | null}) {
  const maximum = Math.max(bands[bands.length-1].bottom, root ?? 0, sensorBand?.bottom ?? 0);
  const y = (depth: number) => 20 + (depth / maximum) * 180;
  return <svg viewBox="0 0 300 225" style={{width:'100%',maxWidth:420}} role="img"
    aria-label="العمق بالسنتيمتر من سطح التربة. الفراغات بلا طبقة موثقة." direction="ltr">
    {bands.map(({top,bottom},i) => <g key={top}>
      <rect x="68" y={y(top)} width="152" height={y(bottom)-y(top)}
        fill={i%2 ? '#c29c70' : '#966740'} stroke="#493321" strokeWidth=".5" />
      {y(bottom)-y(top) >= 16 && <text x="144" y={y((top+bottom)/2)+4} fontSize="12"
        textAnchor="middle" fill={i%2 ? '#201810' : '#fff'}>{top}–{bottom}</text>}
    </g>)}
    {[0, maximum/2, maximum].map(depth => <text key={depth} x="60" y={y(depth)+4}
      fontSize="12" textAnchor="end" fill="currentColor">{Number(depth.toFixed(2))}</text>)}
    {root != null && <path d={`M68 ${y(root)}h152`} stroke="currentColor" strokeDasharray="5 3" strokeWidth="2" />}
    {sensorBand && <rect x="233" y={y(sensorBand.top)} width="12" height={y(sensorBand.bottom)-y(sensorBand.top)} fill="#259dd7"/>}
  </svg>;
}

function Profile({profile, sensorBand, asOf, now}: {profile: Row; sensorBand: Band | null; asOf:string; now:number}) {
  const summary = buildSoilWorkspaceSummary(profile, {});
  const raw: unknown[] = Array.isArray(profile.layers) ? profile.layers : [];
  const layers: Layer[] = raw.map(record).map(row => ({band:depths(row), properties:record(row.properties)}))
    .sort((a,b) => (a.band?.top ?? Infinity) - (b.band?.top ?? Infinity) || 0);
  if (!layers.length) return <p>لا طبقات في هذه اللقطة.</p>;
  const bands = layers.flatMap(l => l.band ? [l.band] : []);
  // Bands that overlap cannot be drawn as one column. What was measured in them is still said.
  const drawable = bands.length === layers.length && bands.every((b,i) => i === 0 || b.top >= bands[i-1].bottom);
  const limit = record(profile.model_inputs).rootable_depth_cm;
  const root = finite(limit) && limit > 0 ? limit : null;
  const available = time(profile.data_available_at);
  const conflicting = Array.isArray(profile.conflicts) ? profile.conflicts.some(isConflict) : false;
  return <>
    <p>لقطة التربة · {new Date(time(profile.effective_at)).toISOString()} · {summary.evidenceLevel}</p>
    <small>بصمة الملف <bdi>{summary.profileHash}</bdi></small>
    {(record(profile.quality_gate).passed !== true || conflicting) &&
      <p>للمراجعة فقط · تعارض أو نقص في الجودة · {summary.qualityGate.reasons.join('، ')}</p>}
    {drawable ? <Drawing bands={bands} root={root} sensorBand={sensorBand}/> :
      <p>تعذّر رسم القطاع بسبب حدود ناقصة أو متداخلة. القياسات في الجداول أدناه.</p>}
    <p>{root != null ? `${drawable ? 'الخط المتقطع ' : ''}حد قابلية التجذّر في التربة (${root} سم)، وليس عمق جذور مقاسًا.` : 'حد قابلية التجذّر غير متاح.'}
      {drawable && sensorBand && ' الشريط الجانبي نطاق الحساس.'}</p>
    <MoistureLayers profile={profile} layers={layers} asOf={asOf} now={now}/>
    <table style={{width:'100%',textAlign:'start',fontSize:'0.9em'}}>
      <caption>عينات الملوحة حسب الموقع والطريقة، وليست متوسط الحقل · دون استنتاج الغسيل</caption>
      <thead><tr><th scope="col">العمق سم</th><th scope="col">القيمة والمصدر والتاريخ</th></tr></thead>
      <tbody>{layers.map((layer, i) => {
        const {shown, withheld} = salinity(layer.properties, available);
        return <tr key={i}>
          <th scope="row"><bdi>{depthLabel(layer.band)}</bdi></th>
          <td>{shown.join(' / ') || 'غير متاح'}{' '}{withheld && <strong style={{display:'block'}}>{withheld}</strong>}</td>
        </tr>;
      })}</tbody>
    </table>
  </>;
}
