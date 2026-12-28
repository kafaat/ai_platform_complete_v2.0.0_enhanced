import { useAuthSessionQueryIdentity } from '../../../hooks/useAuth';
import { useQuery } from '@tanstack/react-query';
import { kongApi, fetchSoilProfileHistory, fetchSoilProfileSnapshot } from '../../../services/api';
import { buildSoilWorkspaceSummary } from '../../../lib/soilWorkspace';

type Props = {fieldId: string; tenantId: string; asOf: string; moisture: unknown};
type Row = Record<string, unknown>;
type Band = {top: number; bottom: number};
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

function sensor(scope: Props, until: number, now: number) {
  const payload = record(scope.moisture);
  const r = record(payload.reading);
  const at = time(r.recorded_at);
  const pct = r.soil_moisture_pct;
  if (payload.field_id !== scope.fieldId || (payload.tenant_id != null && payload.tenant_id !== scope.tenantId)
    || (r.tenant_id != null && r.tenant_id !== scope.tenantId) || (r.field_id != null && r.field_id !== scope.fieldId)
    || (r.received_at != null && !(at <= time(r.received_at) && time(r.received_at) <= until))
    || !(at <= until) || new Date(at).toISOString().slice(0,10) !== scope.asOf) {
    return {note:'لا قراءة حساس مطابقة لليوم المختار.', band:null};
  }
  // The platform has already normalised fractional units to percent.
  const label = r.unit_kind === 'vwc_pct' ? 'رطوبة حجمية' : r.unit_kind === 'available_pct' ? 'نسبة الماء المتاح' : null;
  if (!label || r.unit_declared !== true || r.quality_status !== 'accepted' || !present(r.calibration_id)
    || !finite(pct) || pct < 0 || pct > 100) {
    return {note:'حُجبت القراءة لغياب دليل المعايرة أو عدم اعتماد الجودة أو الوحدة أو القيمة.', band:null};
  }
  const band = r.depth_declared === true ? depths(r) : null;
  const depth = band ? `${band.top}–${band.bottom} سم` : 'عمق غير موثق';
  const source = present(r.device_id) ? r.device_id : 'غير محدد';
  // shared/contracts/soil/moisture_policy.py: SOIL_MOISTURE_SENSOR_TTL_S
  const archive = now - at > 4 * 3_600_000 ? 'قراءة أرشيفية · ' : '';
  return {band, note:`${archive}${label} ${pct}٪ · ${depth} · جهاز ${source} · معرّف المعايرة ${r.calibration_id} · ${new Date(at).toISOString()}`};
}

const methods = [
  ['ec','ECe'], ['ec_1_1','EC 1:1'], ['ec_1_2_5','EC 1:2.5'], ['ec_1_5','EC 1:5'],
  ['ec_unspecified','EC طريقة مجهولة'], ['bulk_ec','EC كتلي'], ['pore_water_ec','EC ماء المسام'],
] as const;

function salinity(properties: Row, until: number) {
  return methods.flatMap(([key, label]) => {
    const p = record(properties[key]);
    // The composer stores every lab sample (including the selected one) in
    // alternatives. The enclosing field snapshot is not the sample location.
    if (key !== 'bulk_ec' && key !== 'pore_water_ec') {
      const samples: unknown[] = Array.isArray(p.alternatives) ? p.alternatives : [];
      return samples.map(record).flatMap(sample => {
        const sampled = time(sample.observed_at);
        const analysed = time(sample.analysed_at);
        if (sample.source_type !== 'laboratory' || sample.accepted !== true
          || sample.unit !== 'dS/m' || !finite(sample.value) || sample.value < 0
          || !(sampled <= until) || (sample.analysed_at != null && !(sampled <= analysed && analysed <= until))) return [];
        const zone = present(sample.zone_id) ? sample.zone_id : 'غير محددة';
        return [`${label} ${sample.value} dS/m · مختبر · منطقة ${zone} · ${new Date(sampled).toISOString().slice(0,10)}`];
      });
    }
    const measured = p.evidence_class === 'measured';
    const at = time(p.observed_at);
    if (!finite(p.value) || p.value < 0 || p.unit !== 'dS/m' || !(at <= until)
      || !present(p.selected_source)) return [];
    const review = p.verification_required === false && measured ? '' : ' · يحتاج تحققًا';
    return [`${label} ${p.value} dS/m · ${p.selected_source} · ${new Date(at).toISOString().slice(0,10)}${review}`];
  });
}

function daySeries(scope: Props, data: unknown, until: number, start: number) {
  let latest: Row | null = null;
  const payload = record(data);
  if (payload.tenant_id !== scope.tenantId || payload.field_id !== scope.fieldId ||
    payload.day !== scope.asOf || !Array.isArray(payload.samples) || payload.samples.length > 512 ||
    typeof payload.truncated !== 'boolean') {
    return {latest:null, view:<p role="status">سجل الأعماق غير متاح لهذا النطاق.</p>};
  }
  let omittedDepth = false;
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
      !finite(value) || value < 0 || value > 100 || !(start <= at && at <= received && received <= until) ||
      (row.channel_id != null && !present(row.channel_id)) ||
      (row.quality_flags != null && (!Array.isArray(row.quality_flags) || row.quality_flags.length !== 0)) ||
      (row.zone_id != null && !present(row.zone_id)) ||
      (row.tenant_id != null && row.tenant_id !== scope.tenantId) ||
      (row.field_id != null && row.field_id !== scope.fieldId)) continue;
    if (row.depth_declared !== true) {
      omittedDepth = true;
      continue;
    }
    if (seen.has(id)) return {latest:null, view:<p role="status">تكرّر معرّف قياس. حُجب سجل الأعماق للمراجعة.</p>};
    seen.add(id);
    if (!latest || at > time(latest.recorded_at)) latest = row;
    const key = JSON.stringify([band.top, band.bottom, row.device_id, row.channel_id, row.zone_id, unit, row.calibration_id]);
    const label = `${band.top}–${band.bottom} سم · ${unit} ٪ · جهاز ${row.device_id} · قناة ${row.channel_id ?? 'غير محددة'} · منطقة ${row.zone_id ?? 'غير محددة'} · معايرة ${row.calibration_id}`;
    if (!series.has(key)) series.set(key, {label,points:[]});
    const group = series.get(key)!;
    group.points.push({at,value,id});
  }
  return {latest, view:<div>
    <h5>قياسات الأعماق · {scope.asOf} UTC</h5>
    {payload.truncated && <p role="status">سجل جزئي · اقتصر الفحص على أحدث 512 سجلًا مطابقًا.</p>}
    {omittedDepth && <p role="status">استُبعدت قراءات لم يُوثّق عمقها.</p>}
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
  const daily = useQuery({...options, refetchInterval: start + 86_400_000 > now ? 60_000 : false,
    queryKey:['scientific','moisture-day',session,fieldId,asOf],
    queryFn: async ({signal}) => (await kongApi.get('/api/v1/fields/' + encodeURIComponent(fieldId) +
      '/soil-moisture', {params:{day:asOf}, signal})).data ?? null});
  if (!enabled) return null;
  const until = Math.min(now, start + 86_400_000 - 1);
  const rows = Array.isArray(history.data) && !history.isError ? history.data : [];
  const profile = selectProfile([current.isError ? null : current.data, ...rows], props, until);
  const day = daySeries(props, daily.isError ? null : daily.data, until, start);
  // A legacy latest reading has no receipt time, flags or supersession proof.
  // Never reuse it for the headline or depth marker outside the eligible day series.
  const moisture = sensor({...props, moisture:{field_id:fieldId,tenant_id:tenantId,reading:day.latest}}, until, now);
  return (
    <section aria-label="قطاع التربة" style={{overflowWrap:'anywhere'}}>
      <h4>التربة والماء · {asOf} UTC</h4>
      {!daily.isLoading && !daily.isError && <p>{moisture.note}</p>}
      <small>يعرض السجل التصحيحات المعروفة حتى نهاية اليوم المحدد بتوقيت UTC، أو حتى الآن لليوم الجاري. القراءة تخص وقت تسجيلها. لا تحدد وحدها جبهة البلل أو جرعة الري.</small>
      {daily.isError ? <p role="status">تعذّر تحميل سجل الأعماق.</p> :
        daily.isLoading ? <p>جارٍ تحميل قياسات الأعماق…</p> :
          day.view}
      {(current.isError || history.isError) && <p role="status">تعذّرت قراءة جزء من سجل التربة.</p>}
      {current.isLoading || history.isLoading ? <p>جارٍ تحميل الطبقات…</p> :
        profile ? <Profile profile={profile} sensorBand={moisture.band} asOf={asOf} /> :
          <p>لا لقطة متاحة لهذا الحقل حتى اليوم المختار ضمن السجل المسترجع.</p>}
    </section>
  );
}

type Layer = Band & {properties: Row};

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
  return {pct, label, source:p.source_id, at:new Date(at).toISOString()};
}

function MoistureLayers({profile,layers,asOf}: {profile: Row; layers: Layer[]; asOf: string}) {
  if (!layers.some(l => l.properties.soil_moisture != null)) return null;
  // A different property can pass the global gate. The composer supplies moisture
  // disqualifications at profile level, without saying which band failed.
  const gate = record(profile.quality_gate);
  if (gate.passed !== true || !Array.isArray(gate.reasons)
    || gate.reasons.some(r => !present(r) || r.startsWith('soil_moisture_') || r === 'synthetic_selected_evidence')
    || !Array.isArray(profile.conflicts) || profile.conflicts.some(c => {
      const property = record(c).property;
      return !present(property) || property === 'soil_moisture';
    })) {
    return <p>حُجبت رطوبة الطبقات لنقص دليل الجودة أو تعارض القراءات.</p>;
  }
  const effective = time(profile.effective_at);
  return <>
    <table style={{width:'100%',textAlign:'start',fontSize:'0.9em'}}>
      <caption>رطوبة الطبقات · قراءات اللقطة ليوم {asOf} UTC</caption>
      <thead><tr><th scope="col">العمق سم</th><th scope="col">نوع النسبة والجهاز ووقت القياس</th></tr></thead>
      <tbody>{layers.map(({top,bottom,properties}) => {
        const reading = layerMoisture(record(properties.soil_moisture),effective,asOf);
        return <tr key={top}>
          <th scope="row"><bdi>{top}–{bottom}</bdi></th>
          <td>{reading ? <>
            {reading.label} {Number(reading.pct.toFixed(3))}٪ · <bdi>{reading.source}</bdi> · <bdi>{reading.at}</bdi>
            <meter min={0} max={100} value={reading.pct} aria-label={reading.label} style={{width:'100%'}}/>
          </> : 'بلا قراءة مؤهلة'}</td>
        </tr>;
      })}</tbody>
    </table>
    <small>سجل وصفي بلا إثبات معايرة أو تزامن بين الأعماق. لا تُقارن الرطوبة الحجمية بنسبة الماء المتاح.</small>
  </>;
}

function Profile({profile, sensorBand, asOf}: {profile: Row; sensorBand: Band | null; asOf:string}) {
  const summary = buildSoilWorkspaceSummary(profile, {});
  const raw: unknown[] = Array.isArray(profile.layers) ? profile.layers : [];
  const layers = raw.map(record).flatMap(row => {
    const band = depths(row);
    return band ? [{...band, properties:record(row.properties)}] : [];
  }).sort((a,b) => a.top - b.top);
  if (!layers.length || layers.length !== raw.length || layers.some((l,i) => i > 0 && l.top < layers[i-1].bottom)) {
    return <p>تعذّر رسم القطاع بسبب حدود ناقصة أو متداخلة.</p>;
  }
  const limit = record(profile.model_inputs).rootable_depth_cm;
  const root = finite(limit) && limit > 0 ? limit : null;
  const maximum = Math.max(layers[layers.length-1].bottom, root ?? 0, sensorBand?.bottom ?? 0);
  const y = (depth: number) => 20 + (depth / maximum) * 180;
  const available = time(profile.data_available_at);
  return <>
    <p>لقطة التربة · {new Date(time(profile.effective_at)).toISOString()} · {summary.evidenceLevel}</p>
    <small>بصمة الملف <bdi>{summary.profileHash}</bdi></small>
    {(record(profile.quality_gate).passed !== true || summary.conflicts.length > 0) &&
      <p>للمراجعة فقط · تعارض أو نقص في الجودة · {summary.qualityGate.reasons.join('، ')}</p>}
    <svg viewBox="0 0 300 225" style={{width:'100%',maxWidth:420}} role="img"
      aria-label="العمق بالسنتيمتر من سطح التربة. الفراغات بلا طبقة موثقة." direction="ltr">
      {layers.map(({top,bottom},i) => <g key={top}>
        <rect x="68" y={y(top)} width="152" height={y(bottom)-y(top)}
          fill={i%2 ? '#c29c70' : '#966740'} stroke="#493321" strokeWidth=".5" />
        {y(bottom)-y(top) >= 16 && <text x="144" y={y((top+bottom)/2)+4} fontSize="12"
          textAnchor="middle" fill={i%2 ? '#201810' : '#fff'}>{top}–{bottom}</text>}
      </g>)}
      {[0, maximum/2, maximum].map(depth => <text key={depth} x="60" y={y(depth)+4}
        fontSize="12" textAnchor="end" fill="currentColor">{Number(depth.toFixed(2))}</text>)}
      {root != null && <path d={`M68 ${y(root)}h152`} stroke="currentColor" strokeDasharray="5 3" strokeWidth="2" />}
      {sensorBand && <rect x="233" y={y(sensorBand.top)} width="12" height={y(sensorBand.bottom)-y(sensorBand.top)} fill="#259dd7"/>}
    </svg>
    <p>{root != null ? `الخط المتقطع حد قابلية التجذّر في التربة (${root} سم)، وليس عمق جذور مقاسًا.` : 'حد قابلية التجذّر غير متاح.'}
      {sensorBand && ' الشريط الجانبي نطاق الحساس.'}</p>
    <MoistureLayers profile={profile} layers={layers} asOf={asOf}/>
    <table style={{width:'100%',textAlign:'start',fontSize:'0.9em'}}>
      <caption>عينات الملوحة حسب الموقع والطريقة، وليست متوسط الحقل · دون استنتاج الغسيل</caption>
      <thead><tr><th scope="col">العمق سم</th><th scope="col">القيمة والمصدر والتاريخ</th></tr></thead>
      <tbody>{layers.map(layer => <tr key={layer.top}>
        <th scope="row"><bdi>{layer.top}–{layer.bottom}</bdi></th>
        <td>{salinity(layer.properties, available).join(' / ') || 'غير متاح'}</td>
      </tr>)}</tbody>
    </table>
  </>;
}
