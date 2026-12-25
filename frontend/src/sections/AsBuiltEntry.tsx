import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useFarms } from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import {
  BUTTON, FIELD, KIND, QUANTITY, UNIT, amount, farmPath, issued, point, refusal, shown, unread, when,
  type AsBuilt, type Asset, type Design, type Detail, type Geometry,
} from '../lib/farmAssets';
import { inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { refusalCode, sessionGet, sessionPost } from '../lib/sessionRequests';
import { AsBuiltVersion, Quantity, ReadFailed } from './AsBuiltVersion';

type Evidence = { field_id: string; task_id: string; version: number };
type Handoff = { evidence_approved?: boolean; approved_evidence?: { version: number | null } | null };
type AsBuiltRecord = {
  design: { specification_id: string; digest: string } | null;
  measurements: Record<string, { value: number; unit?: string }>;
  geometry: Geometry | null; difference_reason: string | null; evidence: Evidence;
};
// The version each record as written was sent after, for as long as the card is on the page: one whose
// answer was lost is sent again as the same request, and the service recognises it.
type Sent = Map<string, number>;

/** A refusal that names quantities, in the words of the form. */
function named(error: unknown): string | undefined {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail as { code?: string; keys?: string[]; differences?: { key: string }[] } | undefined;
  const names = (keys: string[] = []) => keys.map(key => key === 'geometry' ? 'الموقع' : QUANTITY[key]?.[0] ?? key).join('، ');
  if (detail?.code === 'difference_reason_required')
    return 'يختلف عن التصميم: ' + names(detail.differences?.map(d => d.key)) + '. اكتب سبب الاختلاف.';
  if (detail?.code === 'measurement_unit') return 'وحدة القياس لا تطابق التصميم: ' + names(detail.keys) + '.';
  return undefined;
}

type Place = { context: InspectionScope; farmId: string; evidence: Evidence; sent: Sent };

function EntryForm({ context, farmId, assetId, evidence, sent }: Place & { assetId: string }) {
  const cache = useQueryClient();
  const path = farmPath(farmId) + '/' + encodeURIComponent(assetId);
  const key = ['farm-asset', context.scope, farmId, assetId, ...context.session.slice(1)];
  const query = useQuery({
    queryKey: key, enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<Detail>(context, path, signal),
  });
  const record = useMutation({
    mutationFn: async ({ body, version }: { body: AsBuiltRecord; version: number }) => {
      const content = JSON.stringify([context.session, farmId, assetId, body]);
      const expected_version = sent.get(content) ?? version;
      sent.set(content, expected_version);
      try {
        const asset = await sessionPost<Detail>(context, path + '/as-built', { ...body, expected_version });
        sent.delete(content);
        return asset.as_built.find(v => v.version === expected_version + 1);
      } catch (error) {
        // Only this refusal says the record is not stored: any other is of this attempt alone, and an
        // earlier one may have been stored without its answer.
        if (refusalCode(error) === 'as_built_version_conflict') sent.delete(content);
        throw error;
      }
    },
    onSettled: async () => {
      if (!inspectionSessionMatches(context)) return;
      await Promise.all([cache.invalidateQueries({ queryKey: key }),
        cache.invalidateQueries({ queryKey: ['farm-assets', context.scope, farmId] })]);
    },
  });
  if (record.isSuccess) return <>
    <p role="status">سُجّل ما رُكّب.</p>
    {record.data && <AsBuiltVersion version={record.data} />}
  </>;
  if (query.isError && unread(query)) return <ReadFailed query={query}>تعذّر جلب الأصل</ReadFailed>;
  if (!query.data) return <p>جارٍ جلب الأصل…</p>;
  return <>
    {query.isError && <ReadFailed query={query}>تعذّر تحديث بيانات الأصل. المعروض آخر ما جُلب.</ReadFailed>}
    <EntryFields asset={query.data} evidence={evidence} record={record} />
  </>;
}

type Recording = { isPending: boolean; isError: boolean; error: unknown; mutate: (request: { body: AsBuiltRecord; version: number }) => void };
const newest = (asset: Detail): Design | undefined => asset.designs[asset.designs.length - 1];

function EntryFields({ asset, evidence, record }: { asset: Detail; evidence: Evidence; record: Recording }) {
  const latest: AsBuilt | undefined = asset.as_built[asset.as_built.length - 1];
  // As the form was opened: what is read later must not change what the typed values are said about.
  const [opened, setOpened] = useState({ evidence, version: latest?.version ?? 0, design: newest(asset),
    seen: asset.designs.map(d => d.design.specification_id) });
  const [design, setDesign] = useState(opened.design);
  const [values, setValues] = useState<Record<string, string>>({});
  const [place, setPlace] = useState({ lon: '', lat: '' });
  const [reason, setReason] = useState('');
  const listed = (one?: Design) => asset.designs.some(d => d.design.specification_id === one?.design.specification_id);
  const designs = !design || listed(design) ? asset.designs : [design, ...asset.designs];
  // A design that left a whole list no longer belongs to the asset; that says nothing of a newer one.
  const gone = !!design && !listed(design) && !asset.designs_truncated;
  const last = newest(asset)?.design.specification_id;
  const newer = !gone && !!last && !opened.seen.includes(last) && last !== design?.design.specification_id;
  const designed = Object.keys(design?.quantities ?? {})
    .filter(name => typeof (design?.quantities[name] ?? 0) === 'number');
  const others = Object.keys(QUANTITY).filter(name => !(name in (design?.quantities ?? {})));
  const typed = [...designed, ...others].map(name => [name, amount(values[name] ?? '')] as const);
  const line = asset.kind === 'main_line' || asset.kind === 'road';
  const geometry = point(place.lon, place.lat);
  const measurements = Object.fromEntries(typed.filter(([, value]) => typeof value === 'number')
    .map(([name, value]) => [name, { value: value as number, ...(designed.includes(name) ? {} : { unit: UNIT[name] }) }]));
  const complete = geometry !== undefined && typed.every(([, value]) => value !== undefined) &&
    (geometry !== null || Object.keys(measurements).length > 0);
  const submit = () => {
    if (!complete) return;
    // Another version is followed only once the service has named it and it was read.
    const version = refusalCode(record.error) === 'as_built_version_conflict' ? latest?.version ?? 0 : opened.version;
    setOpened({ ...opened, version });
    record.mutate({ version, body: {
      design: design ? { specification_id: design.design.specification_id, digest: design.design.digest } : null,
      measurements, geometry, difference_reason: reason.trim() || null, evidence: opened.evidence,
    } });
  };
  const input = (name: string) => <label key={name} className="block"><Quantity name={name} />
    {designed.includes(name) && <> · التصميم <span dir="ltr">{shown(design?.quantities[name])}</span></>}
    <input className={FIELD} inputMode="decimal" dir="ltr" value={values[name] ?? ''}
      onChange={e => setValues({ ...values, [name]: e.target.value })} />
    {amount(values[name] ?? '') === undefined && <span role="alert">اكتب رقمًا، أو اترك الخانة فارغة إن لم يُقَس.</span>}</label>;

  return <form aria-label="تسجيل ما رُكّب" onSubmit={e => { e.preventDefault(); submit(); }}>
    <fieldset disabled={record.isPending} className="flex flex-col gap-2">
      {latest && <p>آخر نسخة مسجلة: {latest.version} · {when(latest.recorded_at)}. يُحفظ هذا القياس نسخة جديدة، وتبقى السابقة.</p>}
      <label className="block">التصميم الذي يُقارَن به <select className={FIELD} value={design?.design.specification_id ?? ''}
        onChange={e => setDesign(designs.find(d => d.design.specification_id === e.target.value))}>
        <option value="">لا تصميم معروف</option>
        {[...designs].reverse().map(d => <option key={d.design.specification_id} value={d.design.specification_id}>
          {d.source_reference} · {issued(d.observed_at)}</option>)}</select></label>
      {asset.designs_truncated && <p role="status">تظهر أحدث مئة تصميم فقط.</p>}
      {gone && <p role="alert">التصميم المختار لم يعد من تصاميم هذا الأصل. اختر غيره.</p>}
      {newer &&
        <p role="status">سُجّل تصميم أحدث منذ فتح النموذج. اختره إن كان هو المقصود.</p>}
      <p>اكتب ما قيس في هذا التفتيش فقط. الخانة الفارغة تُسجَّل «لم يُقَس»، ولا تُعدّ مطابقة.</p>
      {designed.map(input)}
      <details open={designed.length === 0}><summary>كميات لا يذكرها التصميم</summary>
        <div className="flex flex-col gap-2">{others.map(input)}</div></details>
      {line ? <p>يُرسم مسار الخط أو الطريق على الخريطة، ولا يُدخَل من هذه الشاشة.</p>
        : <div className="flex flex-wrap gap-3">
          <label className="block">خط الطول المقيس <input className={FIELD} inputMode="decimal" dir="ltr" value={place.lon}
            onChange={e => setPlace({ ...place, lon: e.target.value })} /></label>
          <label className="block">خط العرض المقيس <input className={FIELD} inputMode="decimal" dir="ltr" value={place.lat}
            onChange={e => setPlace({ ...place, lat: e.target.value })} /></label>
          {geometry === undefined && <p role="alert">اكتب الخطين معًا بالدرجات العشرية، أو اتركهما فارغين إن لم يُقَس الموقع.</p>}
        </div>}
      <label className="block">سبب الاختلاف عن التصميم، إن وُجد <textarea className={FIELD} value={reason} maxLength={2000}
        onChange={e => setReason(e.target.value)} /></label>
      <button type="submit" className={BUTTON} disabled={!complete}>تسجيل ما رُكّب</button>
    </fieldset>
    {record.isError && <p role="alert">{named(record.error) ?? refusal(record.error)}</p>}
  </form>;
}

function Assets({ context, farmId, evidence, sent }: Place) {
  const [assetId, setAssetId] = useState('');
  const list = useQuery({
    queryKey: ['farm-assets', context.scope, farmId, ...context.session.slice(1)],
    enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<{ assets: Asset[]; truncated: boolean }>(context, farmPath(farmId) + '?limit=500', signal),
  });
  if (list.isError && unread(list)) return <ReadFailed query={list}>تعذّر جلب أصول المزرعة</ReadFailed>;
  if (!list.data) return <p>جارٍ جلب أصول المزرعة…</p>;
  const live = list.data.assets.filter(a => a.status !== 'retired');
  if (live.length === 0) return <p>لا أصول في هذه المزرعة. تُسجَّل الأصول من صفحة المعدّات.</p>;
  return <>
    {list.isError && <ReadFailed query={list}>تعذّر تحديث قائمة الأصول. المعروض آخر ما جُلب.</ReadFailed>}
    <label className="block">الأصل المفتَّش <select className={FIELD} value={assetId} onChange={e => setAssetId(e.target.value)}>
      <option value="">اختر الأصل</option>
      {live.map(a => <option key={a.asset_id} value={a.asset_id}>{KIND[a.kind]} · {a.name}</option>)}</select></label>
    {list.data.truncated && <p role="status">تظهر أول 500 أصل فقط.</p>}
    {assetId && <EntryForm key={assetId} context={context} farmId={farmId} assetId={assetId} evidence={evidence} sent={sent} />}
  </>;
}

function Entry({ context, fieldId, taskId, sent }: { context: InspectionScope; fieldId: string; taskId: string; sent: Sent }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  const handoff = useQuery({
    queryKey: ['inspection-approved-evidence', context.scope, fieldId, taskId, ...context.session.slice(1)],
    enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<Handoff>(context, '/api/v1/field-tasks/fields/' + encodeURIComponent(fieldId)
      + '/tasks/' + encodeURIComponent(taskId) + '/handoff', signal),
  });
  if (handoff.isError && unread(handoff)) return <ReadFailed query={handoff}>تعذّر جلب نتيجة التفتيش</ReadFailed>;
  if (farms.isError && !farms.data) return <p role="alert">تعذّر جلب المزارع</p>;
  if (!handoff.data || !farms.data) return <p>جارٍ جلب نتيجة التفتيش…</p>;
  const version = handoff.data.evidence_approved === true ? handoff.data.approved_evidence?.version : null;
  if (!version) return <p>لا يُسجَّل ما رُكّب إلا من نتيجة تفتيش معتمدة.</p>;
  const farmId = chosen || (farms.data.length === 1 ? farms.data[0].farm_id : '');
  return <>
    <label className="block">مزرعة الأصل <select className={FIELD} value={farmId} onChange={e => setChosen(e.target.value)}>
      <option value="">اختر المزرعة</option>
      {farms.data.map(f => <option key={f.farm_id} value={f.farm_id}>{f.name}</option>)}</select></label>
    {farmId && <Assets key={farmId} context={context} farmId={farmId} sent={sent}
      evidence={{ field_id: fieldId, task_id: taskId, version }} />}
  </>;
}

/** What an approved inspection measured on an asset as installed (ADR-0057), beside its design. */
export function AsBuiltEntry({ fieldId, taskId }: { fieldId: string; taskId: string }) {
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const [open, setOpen] = useState(false);
  const sent = useRef<Sent>(new Map());
  const context = inspectionScope(session, token);
  if (!context || !['owner', 'manager', 'agronomist'].includes(normalizeRole(context.session[2]))) return null;
  return <section aria-label="ما رُكّب فعلًا" className="my-2 space-y-2 text-sm">
    <button type="button" className="underline" aria-expanded={open} onClick={() => setOpen(!open)}>تسجيل ما رُكّب من هذا التفتيش</button>
    {open && <Entry key={JSON.stringify([context.session, fieldId, taskId])} context={context} fieldId={fieldId} taskId={taskId} sent={sent.current} />}
  </section>;
}

export default AsBuiltEntry;
