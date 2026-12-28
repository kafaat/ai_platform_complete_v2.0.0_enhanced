import { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { seasonWaterPeriod,seasonIrrigationMm } from '../../../lib/seasonWaterEvidence';
import { useAgronomicReplay, useFieldWaterEfficiency } from '../../../hooks/useApi';
import { useAuthSessionQueryIdentity } from '../../../hooks/useAuth';
import { isPageEnabled } from '../../../lib/featureFlags';
import { kongApi, type Device, type SeasonSummary } from '../../../services/api';
import { GrowthSection } from './GrowthSection';
import { SoilSection } from './SoilSection';
import { TerrainSection } from './TerrainSection';
import { exportPanel } from './exportPanel';

type Props = {
  fieldId: string; tenantId: string; fieldName: string; seasons: SeasonSummary[];
  phenology: unknown; nitrogen: unknown; moisture: unknown; devices?: Device[];
};
type Scope = { fieldId: string; tenantId: string; seasonId: string; sowingDate: string };
const validDay = (d: string) => /^\d{4}-\d{2}-\d{2}$/.test(d) && new Date(d).toJSON()?.slice(0,10) === d;
const utcDay = () => new Date().toISOString().slice(0,10);

// Owner events are UTC days or explicitly zoned timestamps. A browser's timezone must not move an event.
export function replayDay(value: string, now: number) {
  if (!validDay(value.slice(0,10)) || (value.length !== 10 &&
    !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)$/.test(value))) return null;
  const time = Date.parse(value);
  return Number.isFinite(time) && time <= now ? new Date(time).toISOString().slice(0,10) : null;
}

export function wheatSeason(p: Pick<Props, 'fieldId'|'seasons'>, today: string) {
  const active = p.seasons.filter(s => s.status === 'active' && s.field_id === p.fieldId);
  const s = active[0];
  if (active.length !== 1 || !s?.season_id?.trim() || !s.sowing_date || !validDay(s.sowing_date)
    || s.sowing_date > today || (s.season_end != null && (!validDay(s.season_end) || s.season_end < today))
    || !Array.isArray(s.crops) || s.crops.length !== 1 || typeof s.crops[0] !== 'string'
    || !['wheat','قمح','القمح'].includes(s.crops[0].trim().toLowerCase())) return null;
  return { ...s, sowing_date: s.sowing_date };
}

function Advisor({scope}: {scope: Scope}) {
  const session = useAuthSessionQueryIdentity();
  const [open,setOpen] = useState(false);
  const { fieldId, tenantId, seasonId, sowingDate } = scope;
  const pack = useQuery({
    queryKey: ['scientific-advisor',session,fieldId,seasonId,sowingDate],
    enabled: open && session?.[0] === tenantId, retry:false,
    queryFn: async ({signal}) => {
      const {data} = await kongApi.get('/api/v1/fields/' + encodeURIComponent(fieldId) + '/ai-context-pack',
        {params:{days:30},signal});
      const s = data?.active_season;
      if (data?.field_id !== fieldId || data.tenant_id !== tenantId || s?.season_id !== seasonId
        || s.sowing_date !== sowingDate || s.field_id !== fieldId || s.tenant_id !== tenantId
        || s.status !== 'active' || !wheatSeason({ fieldId, seasons:[s] },utcDay())
        || typeof data.generated_at !== 'string'
        || !Number.isFinite(Date.parse(data.generated_at)) || Date.parse(data.generated_at) > Date.now()
        || typeof data.ai_context_summary_ar !== 'string' || !data.ai_context_summary_ar.trim()) return null;
      return {text:data.ai_context_summary_ar as string, at:data.generated_at as string,
        complete:data.readiness?.complete === true};
    },
  });
  return <section>
    <button type="button" aria-expanded={open} onClick={()=>setOpen(!open)}>سياق المستشار الحالي</button>
    {open && (pack.isFetching ? <p role="status">جارٍ جلب الأدلة…</p> :
      pack.isError || !pack.data ? <p>تعذّرت مطابقة أدلة المستشار بالموسم.</p> :
      <><p>ملخص الحقل لآخر 30 يومًا · {pack.data.at}</p>
      <p>{pack.data.complete ? 'اكتملت قراءة المصادر' : 'بعض المصادر ناقصة'} · للشرح فقط</p>
      <p>{pack.data.text}</p></>)}
  </section>;
}

function WheatView({p,season}: {p:Props;season:NonNullable<ReturnType<typeof wheatSeason>>}) {
  const {tenantId,fieldId} = p;
  const today = utcDay();
  const [day,setDay] = useState(today);
  const [error,setError] = useState(false);
  const report = useRef<HTMLDivElement>(null);
  const scope = {tenantId,fieldId,seasonId:season.season_id,sowingDate:season.sowing_date};
  const replay = useAgronomicReplay(isPageEnabled('replay-map') ? fieldId : undefined);
  const source = replay.data;
  const events = !replay.isError && !replay.isPlaceholderData && source?.tenant_id === tenantId && source.field_id === fieldId
    && Array.isArray(source.events) ? source.events.filter(e => typeof e?.date === 'string'
      && replayDay(e.date, Date.now()) !== null
      && typeof e.label_ar === 'string' && typeof e.track_ar === 'string'
      && ['irrigation','weather','ndvi'].includes(e.track)) : null;
  const selected = events?.filter(e => replayDay(e.date, Date.now()) === day);
  const period = seasonWaterPeriod(fieldId,season,p.seasons,day);
  const water = useFieldWaterEfficiency(fieldId,period);
  const mm = seasonIrrigationMm(fieldId,period,water.isError || water.isPlaceholderData ? null : water.data);
  const range = (Date.parse(today)-Date.parse(scope.sowingDate))/86400000;
  const offset = (Date.parse(day)-Date.parse(scope.sowingDate))/86400000;
  const pick = (d:string) => { if(validDay(d) && d >= scope.sowingDate && d <= today) setDay(d); };
  return <div dir="rtl" data-testid="wheat-science" style={{background:'#fafbf6',color:'#173f38',padding:12,borderRadius:14,overflowWrap:'anywhere',lineHeight:1.75}}>
    <label>يوم العرض UTC <input type="date" min={scope.sowingDate} max={today} value={day} onChange={e=>pick(e.target.value)}/></label>
    <input type="range" aria-label="أيام من البذار" aria-valuetext={day+" UTC"} style={{width:'100%'}} min={0} max={range} value={offset}
      onChange={e=>pick(new Date(Date.parse(scope.sowingDate)+e.target.valueAsNumber*86400000).toISOString().slice(0,10))}/>
    <div ref={report}>
      <h3>قمح · {p.fieldName}</h3>
      <p>الحقل {fieldId} · الموسم {scope.seasonId} · البذار {scope.sowingDate}</p>
      <p role="status" aria-atomic="true">يوم العرض {day} UTC · بيانات للقراءة فقط</p>
      <p>الصنف · {season.cultivar?.trim() || 'غير مثبت'} · القبول الميداني معلّق حتى مراجعة المسح والعداد والمجسات.</p>
      <GrowthSection {...scope} season={season} asOf={day} phenology={p.phenology} nitrogen={p.nitrogen}/>
      <h4>دفتر مياه الحقل</h4>
      <p>{mm === null || !period ? 'لا إجمالي موثّق للأيام المكتملة.' :
        `إجمالي الري المسجّل من ${period.from} إلى ${period.to} · ${mm} ملم`}</p>
      <small>يشمل الأيام المكتملة قبل يوم العرض. قد يتضمن بلاغات ميدانية.</small>
      <h4>سجل الحقل في اليوم المختار</h4>
      {!events ? <p>سجل الأحداث غير متاح.</p> : selected?.length
        ? selected.map((e,i)=><p key={i}>{e.track_ar} · {e.label_ar} · {e.date}</p>)
        : <p>لا أحداث معروضة. لا يُستنتج من ذلك أن الري صفر.</p>}
      <SoilSection fieldId={fieldId} tenantId={tenantId} asOf={day} moisture={p.moisture}/>
      {day === today && <Advisor scope={scope}/>}
      <TerrainSection fieldId={fieldId} tenantId={tenantId} devices={p.devices}/>
    </div>
    <p>التصدير يشمل النص والرسوم الثنائية المتاحة. التضاريس مرجع مكاني مستقل عن اليوم.</p>
    {(['SVG','PNG','طباعة / PDF'] as const).map(format=>
      <button key={format} type="button" style={{margin:4,padding:5,border:'1px solid #37705d',borderRadius:6}}
        onClick={()=>{setError(false); if(report.current) void exportPanel(report.current,day,format).catch(()=>setError(true));}}>{format}</button>)}
    {error && <p role="alert">تعذّر التصدير. قلّل طول التقرير أو استخدم الطباعة.</p>}
  </div>;
}

export default function ScientificPanel(p: Props) {
  const session = useAuthSessionQueryIdentity();
  const season = wheatSeason(p,utcDay());
  const [open,setOpen] = useState(false);
  if (!session || session[0] !== p.tenantId || !season || season.tenant_id !== p.tenantId) return null;
  return <div className="mb-3">
    <button type="button" aria-expanded={open} className="rounded-xl px-3 py-2 bg-emerald-800 text-white"
      onClick={()=>setOpen(!open)}>مقطع القمح والتربة</button>
    {open && <WheatView key={JSON.stringify([session,p.fieldId,season.season_id,season.sowing_date])} p={p} season={season}/>}
  </div>;
}
