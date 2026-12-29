import { useState } from 'react';
import { FieldReferenceCheck } from './FieldReferenceCheck';
import { Link } from 'react-router';
import { western } from '../lib/sessionRequests';
import type { Calibration, Change, ConnectorBinding, ConnectorOption, ConnectorProfile, Definition, Measurements } from '../services/api/fieldMeasurements';

type Props = {data: Measurements; def: Definition; save: (change: Change) => void};
const input = 'mt-1 w-full min-w-0 rounded-lg border border-slate-600 bg-slate-950 p-2 text-sm';
const button = 'rounded-lg border border-emerald-500 px-3 py-2 text-sm text-emerald-200';
const layout = 'grid grid-cols-1 gap-3 sm:grid-cols-2';
const names = {signed:'مجس بقناة موقّعة', station:'تقرير محطة يومي موقّع', soil:'مجس معتمد من خدمة التربة'};
const statuses = {pending:'بانتظار المراجعة', approved:'معتمد', rejected:'مرفوض', invalid:'تغيّر نطاق الحقل أو الجهاز'};
const labels = {
  low:'القراءة الخام الدنيا', standard_low:'القيمة المرجعية الدنيا', high:'القراءة الخام العليا',
  standard_high:'القيمة المرجعية العليا', check:'قراءة التحقق الخام', standard_check:'مرجع التحقق المستقل',
  tolerance:'الخطأ المطلق المسموح',
};

function preview(c: Calibration) {
  if (!(c.low<c.check && c.check<c.high && c.standard_low<c.standard_check && c.standard_check<c.standard_high)) return;
  const slope = (c.standard_high-c.standard_low)/(c.high-c.low);
  const value = c.standard_low + (c.check-c.low)*slope;
  const error = Math.abs(value-c.standard_check);
  return {value,error, pass:c.tolerance>0 && c.tolerance<c.standard_high-c.standard_low && error<=c.tolerance};
}

function number(raw: string) {
  const s = western(raw.trim()).replace(/−/g, '-');
  return /^-?(?:\d+(?:\.\d+)?|\.\d+)$/.test(s) ? Number(s) : NaN;
}

function Setup({data,def,save,option}: Props & {option: ConnectorOption}) {
  const devices = (Array.isArray(data.devices) ? data.devices : []).filter(d => d && typeof d.device_id==='string' && typeof d.name==='string' && option.types.includes(d.type));
  const [values,setValues] = useState<Record<string,string>>({});
  const [error,setError] = useState('');
  const calibration = Object.fromEntries(Object.keys(labels).map(k=>[k,number(values[k]??'')])) as Calibration;
  const result = preview(calibration);
  function numeric(key:string,label:string) {
    return <label key={key}>{label}
      <input required dir="ltr" className={input} value={values[key]??''}
        onChange={e=>setValues({...values,[key]:e.target.value})}/>
    </label>;
  }
  function submit(form:HTMLFormElement) {
    const fd=new FormData(form);
    const read=(k:string)=>String(fd.get(k)??'').trim();
    const start=Date.parse(read('valid_from')), end=Date.parse(read('valid_until'));
    const ttl=number(values.max_minutes??'');
    if(!Number.isInteger(ttl)||ttl<1||ttl>option.max_minutes) return setError('تحقّق من عمر القراءة بالدقائق.');
    if(!(start<=Date.now() && Date.now()<end)) return setError('يجب أن تشمل صلاحية المعايرة الوقت الحالي.');
    if(!read('certificate')) return setError('أدخل مرجع شهادة المعايرة.');
    const p: ConnectorProfile = {device_id:read('device'),certificate:read('certificate'),
      valid_from:new Date(start).toISOString(),valid_until:new Date(end).toISOString(),max_minutes:ttl};
    if(option.kind==='soil') {
      p.depth_from_cm=number(values.top??''); p.depth_to_cm=number(values.bottom??'');
      if(!(p.depth_from_cm>=0 && p.depth_to_cm>p.depth_from_cm)) return setError('يلزم عمق نهاية أكبر من عمق البداية.');
    }
    if(option.kind==='signed') {
      if(!result?.pass) return setError('تحقّق من ترتيب النقاط ومن الخطأ المسموح في الشهادة.');
      p.channel=read('channel'); p.raw_unit=read('raw_unit'); p.calibration=calibration;
    }
    save({action:'bind',profile:p});
  }
  const deviceQuery = new URLSearchParams({field_id:data.field_id,season_id:data.season_id??'',measurement:def.code,types:option.types.join(',')});
  return <div className="space-y-2">
    <p><Link className="text-emerald-200 underline" to={'/ops/devices?'+deviceQuery.toString()}>تسجيل جهاز في الحقل</Link></p>
    {!devices.length ? <p>لا يوجد جهاز متوافق مسجّل في هذا الحقل. يمكنك استخدام النموذج اليدوي.</p> :
    <form aria-label="تهيئة موصل القياس" className="space-y-3" onChange={()=>setError('')}
      onSubmit={e=>{e.preventDefault();submit(e.currentTarget);}}>
      <label className="block">الجهاز المرتبط بالحقل
        <select name="device" defaultValue="" required className={input}>
          <option value="">اختر الجهاز</option>
          {devices.map(d=><option key={d.device_id} value={d.device_id}>{d.name} · {d.device_id}</option>)}
        </select>
      </label>
      <div className={layout}>
        <label>مرجع شهادة المعايرة<input name="certificate" className={input} maxLength={120} required/></label>
        {numeric('max_minutes','أقصى عمر للقراءة بالدقائق (1–'+option.max_minutes+')')}
        <label>بدء المعايرة بالتوقيت المحلي<input className={input} type="datetime-local" name="valid_from" required/></label>
        <label>انتهاء المعايرة بالتوقيت المحلي<input className={input} type="datetime-local" name="valid_until" required/></label>
      </div>
      {option.kind==='soil' && <>
        <p>طابق مرجع المعايرة وعمق المجس مع سجل خدمة التربة. تعتمد الخدمة القراءة أولًا.</p>
        <div className={layout}>{numeric('top','بداية العمق (سم)')}{numeric('bottom','نهاية العمق (سم)')}</div>
      </>}
      {option.kind==='station' && <p>يجب أن تغطي الشهادة كامل يوم UTC المقاس. استورد التقرير الموقّع من محطة الطقس بعد إغلاق اليوم.</p>}
      {option.kind==='signed' && <>
        <p>انقل نقطتي المعايرة الخطية ونقطة تحقق مستقلة من الشهادة. القيم المرجعية والخطأ بوحدة <bdi>{def.unit}</bdi>. لا يُقبل قياس خارج المجال.</p>
        <div className={layout}>
          <label>رمز القناة<input name="channel" dir="ltr" className={input} pattern="[A-Za-z0-9_.\-]+" maxLength={64} required/></label>
          <label>وحدة الإشارة الخام<input name="raw_unit" dir="ltr" className={input} maxLength={20} required/></label>
          {Object.entries(labels).map(([key,label])=>numeric(key,label))}
        </div>
        {result && <p role="status">القراءة المصحّحة {result.value.toFixed(3)} · الخطأ {result.error.toFixed(3)} · {result.pass?'ضمن السماح':'خارج السماح'}</p>}
        <p>يُضبط مفتاح التوقيع على الخادم والمجس خارج المتصفح. لا تُدخل أي مفتاح في النموذج.</p>
      </>}
      <p>يوقف الطلب اختيار المصدر الآلي السابق حتى المراجعة. يبقى البديل اليدوي المعتمد متاحًا حسب الإعداد.</p>
      {error && <p role="alert" className="text-amber-200">{error}</p>}
      <button className={button} type="submit">إرسال الربط للمراجعة</button>
    </form>}
  </div>;
}

function Current({data,def,save,b}:Props & {b: ConnectorBinding}) {
  const p=b.profile;
  const [disconnect,setDisconnect]=useState(false);
  const canReview=data.can_review && data.reviewable_codes.includes(def.code) && b.submitted_by.trim().toLowerCase()!==data.actor_id.trim().toLowerCase();
  const invalid=b.status==='invalid' || !p || !names[p.kind] || !Number.isFinite(Date.parse(p.valid_until)) || !Number.isFinite(Date.parse(p.valid_from));
  const expired=invalid || Date.parse(p.valid_until)<=Date.now();
  const config={tenant_id:data.tenant_id,field_id:data.field_id,season_id:data.season_id,code:def.code,
    binding_id:b.id,device_id:p.device_id,channel:p.channel,raw_unit:p.raw_unit};
  return <div className="space-y-2 break-words">
    {invalid ? <p role="alert">تعذّر التحقق من الربط. راجع نطاق الجهاز وأعد التهيئة.</p> : <>
    <p>{statuses[b.status]} · <bdi>{p.device_id}</bdi> · الشهادة <bdi>{p.certificate}</bdi></p>
    <p>من {new Date(p.valid_from).toLocaleString('ar')} إلى {new Date(p.valid_until).toLocaleString('ar')} · {p.max_minutes} دقيقة</p>
    {expired && <p className="text-amber-200">انتهت المعايرة. أرسل شهادة سارية.</p>}
    {p.kind==='soil' && <p>العمق من {p.depth_from_cm} إلى {p.depth_to_cm} سم</p>}
    {p.kind==='signed' && p.calibration && <>
      <p>القناة <bdi>{p.channel}</bdi> · من <bdi>{p.raw_unit}</bdi> إلى <bdi>{def.unit}</bdi></p>
      <dl className={layout}>{Object.entries(labels).map(([key,label])=><div key={key}><dt>{label}</dt>
        <dd dir="ltr">{p.calibration?.[key as keyof Calibration]}</dd></div>)}</dl>
      <p>{b.key_ready?'مفتاح الخادم مهيّأ':'مفتاح الجهاز غير مهيّأ على الخادم'}</p>
      <p>{b.sampled_at?'آخر عينة موقّعة · '+new Date(b.sampled_at).toLocaleString('ar'):'لم تصل عينة موقّعة لهذا الربط'}</p>
      {b.status==='approved' && !expired && data.can_configure && <a className="block text-emerald-200 underline"
        href={'data:application/json;charset=utf-8,'+encodeURIComponent(JSON.stringify(config,null,2))}
        download={def.code+'-probe.json'}>تنزيل إعدادات الموصّل دون مفاتيح</a>}
    </>}
    <FieldReferenceCheck data={data} def={def} binding={b}/>
    </>}
    {b.review_note && <p>قرار المراجعة · {b.review_note}</p>}
    {!invalid && b.status==='pending' && (canReview ?
      <form aria-label="مراجعة معايرة الجهاز" className="space-y-2" onSubmit={e=>{
        e.preventDefault();
        const form=new FormData(e.currentTarget);
        save({action:'review_binding',binding_id:b.id,decision:form.get('decision')==='approved'?'approved':'rejected',review_note:String(form.get('note')).trim()});
      }}>
        <label>القرار<select className={input} required name="decision" defaultValue="">
          <option value="">اختر بعد التحقق من الأصل</option>
          <option value="approved" disabled={expired}>اعتماد الربط</option><option value="rejected">رفض الربط</option>
        </select></label>
        <label>ملاحظات المراجع<textarea name="note" minLength={3} maxLength={500} required className={input}/></label>
        <button type="submit" className={button}>حفظ قرار المعايرة</button>
      </form> : <p>يتطلب الاعتماد مراجعًا آخر مخوّلًا بهذا القياس.</p>)}
    {data.can_configure && <div className="space-y-2">
      <button type="button" className={button} onClick={()=>setDisconnect(!disconnect)}>{disconnect?'تراجع':'إلغاء تخصيص الجهاز'}</button>
      {disconnect && <div><p>سيعود المصدر الافتراضي إن توفّر. اختر اليدوي فقط لمنع ذلك.</p>
        <button className={button} type="button" onClick={()=>save({action:'unbind',binding_id:b.id})}>تأكيد فك الربط</button></div>}
    </div>}
  </div>;
}

export function ConnectorPanel(props:Props) {
  const {data,def}=props;
  const option=data.connector_options?.[def.code];
  const binding=data.bindings?.[def.code];
  if(!option || !Array.isArray(option.types) || !names[option.kind] || (!data.can_configure && !binding)) return null;
  return <section className="min-w-0 space-y-3 rounded-xl border border-slate-700 bg-slate-900/60 p-4 text-sm">
    <h4 className="font-semibold text-emerald-200">موصّل الجهاز · {names[option.kind]}</h4>
    {binding && (typeof binding.id==='string' && typeof binding.submitted_by==='string' &&
      (binding.review_note==null || typeof binding.review_note==='string') ?
      <Current key={binding.id} {...props} b={binding}/> : <p role="alert">تعذّر عرض إعدادات الربط.</p>)}
    {data.can_configure && <details>
      <summary className="cursor-pointer py-1">{binding?'تغيير الجهاز أو تجديد المعايرة':'ربط جهاز ومعايرته'}</summary>
      <Setup {...props} option={option}/>
    </details>}
  </section>;
}
