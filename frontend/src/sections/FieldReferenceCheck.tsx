import { useEffect, useState } from 'react';
import { western } from '../lib/sessionRequests';
import type { ConnectorBinding, Definition, Measurements } from '../services/api/fieldMeasurements';

type Props = {data: Measurements; def: Definition; binding: ConnectorBinding};

// An independent spot check of the selected sample. It cannot approve a device,
// write a fact, change calibration coefficients or issue equipment commands.
export function FieldReferenceCheck({data, def, binding}: Props) {
  const row = data.facts?.[def.code];
  const p = binding.profile;
  const measured = row?.values?.value;
  const observed = Date.parse(row?.observed_at ?? '');
  const expires = Math.min(Date.parse(p.valid_until), observed + p.max_minutes * 60000);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!Number.isFinite(expires) || expires <= now) return;
    const id = window.setTimeout(() => setNow(Date.now()), Math.min(expires - now + 1, 60000));
    return () => window.clearTimeout(id);
  }, [expires, now]);
  if (binding.status !== 'approved' || !binding.key_ready || p.kind !== 'signed' ||
      row?.binding_id !== binding.id || row.bound_device_id !== p.device_id ||
      row.bound_certificate !== p.certificate || row.mode !== 'auto' || row.status !== 'available' ||
      row.source !== 'auto' || !row.source_ref?.startsWith('probe:') ||
      typeof measured !== 'number' || !Number.isFinite(measured) || !data.season_id ||
      !(Date.parse(p.valid_from) <= observed && observed === Date.parse(binding.sampled_at ?? '') &&
        observed <= now && now < expires) || !p.calibration || !(p.calibration.tolerance > 0)) return null;
  const identity = JSON.stringify([data.tenant_id, data.actor_id, data.field_id, data.season_id, binding.id,
    row.source_ref, observed, measured]);
  return <Comparison key={identity} data={data} def={def} binding={binding}
    sample={{observed, measured, expires, ref: row.source_ref}}/>;
}

function Comparison({data, def, binding, sample}: Props & {
  sample: { observed: number; measured: number; expires: number; ref: string };
}) {
  const [reference, setReference] = useState('');
  const [instrument, setInstrument] = useState('');
  const [time, setTime] = useState('');
  const c = binding.profile.calibration!;
  const raw = western(reference.trim()).replace(/−/g, '-');
  const value = /^-?(?:\d+(?:\.\d+)?|\.\d+)$/.test(raw) ? Number(raw) : NaN;
  const at = Date.parse(time);
  const delta = Math.abs(value - sample.measured);
  const current = Date.now();
  const problem = !instrument.trim() ? 'سجّل مرجع أداة المقارنة المستقلة.' :
    !(value >= c.standard_low && value <= c.standard_high) ? 'أدخل قيمة ضمن مجال المعايرة.' :
    !(at <= current && Math.abs(at - sample.observed) <= 60000) ? 'قارن قراءتين بينهما دقيقة على الأكثر.' :
    current >= sample.expires ? 'انتهت صلاحية العينة. حدّث القراءات.' : '';
  const result = {
    schema:'field_spot_check.v1', tenant_id:data.tenant_id, field_id:data.field_id, season_id:data.season_id,
    code:def.code, unit:def.unit, binding_id:binding.id, device_id:binding.profile.device_id,
    certificate:binding.profile.certificate, sample_ref:sample.ref, measured:sample.measured,
    observed_at:new Date(sample.observed).toISOString(), reference:value, instrument:instrument.trim(),
    reference_at: Number.isFinite(at) ? new Date(at).toISOString() : null,
    absolute_error:delta, tolerance:c.tolerance, within_tolerance:delta <= c.tolerance, authority:'none',
  };
  const input = 'mt-1 w-full min-w-0 rounded-lg border border-slate-600 bg-slate-950 p-2';
  return <details className="space-y-2 rounded-lg border border-slate-600 p-3">
    <summary className="cursor-pointer font-semibold">مقارنة ميدانية بعينة مرجعية</summary>
    <p>قارن في الموضع نفسه وبالوحدة نفسها خلال دقيقة من الرصد. المقارنة محلية ولا تغيّر الاعتماد أو المعايرة.</p>
    <p>قراءة الجهاز <bdi>{sample.measured} {def.unit}</bdi> · {new Date(sample.observed).toLocaleString('ar')}</p>
    <label className="block">مرجع الأداة المستقلة<input className={input} value={instrument}
      maxLength={100} onChange={e => setInstrument(e.target.value)}/></label>
    <label className="block">القيمة المرجعية الميدانية <bdi>{def.unit}</bdi><input className={input}
      inputMode="decimal" value={reference} onChange={e => setReference(e.target.value)}/></label>
    <label className="block">وقت المقارنة المحلي<input type="datetime-local" step="1" className={input}
      value={time} onChange={e => setTime(e.target.value)}/></label>
    <p role="status">{problem || (result.within_tolerance ? 'ضمن السماحية' : 'خارج السماحية. راجع الجهاز واختر الإدخال اليدوي عند الحاجة.')}</p>
    {!problem && <>
      <p>الخطأ المطلق <bdi>{Number(delta.toPrecision(8))} {def.unit}</bdi> · الحد <bdi>{c.tolerance} {def.unit}</bdi></p>
      <a className="block text-emerald-200 underline" href={'data:application/json;charset=utf-8,'+encodeURIComponent(JSON.stringify(result,null,2))}
        download={def.code+'-spot-check.json'} onClick={e=>{if(Date.now()>=sample.expires) e.preventDefault();}}>
        تنزيل نتيجة المقارنة المحلية
      </a>
    </>}
  </details>;
}
