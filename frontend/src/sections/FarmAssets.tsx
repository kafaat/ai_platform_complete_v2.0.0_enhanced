import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useFarms } from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import {
  BUTTON, FIELD, KIND, STATUS, farmPath, issued, point, refusal, shown, unread, when,
  type Asset, type Detail, type Geometry, type Kind, type Revision, type State, type Status,
} from '../lib/farmAssets';
import { sessionGet, sessionPost } from '../lib/sessionRequests';
import type { Equipment } from '../services/api';
import { AsBuiltVersion, Quantity, ReadFailed } from './AsBuiltVersion';
import { AssetDesignEntry } from './AssetDesignEntry';

type Change = State & { reason: string };

const REFERENCE: Record<string, string> = {
  equipment: 'معدّة', well: 'بئر في سجل الري', pump: 'مضخة في سجل الري', machine: 'آلة ري', hydraulic_node: 'عقدة هيدروليكية',
};
type Place = { context: InspectionScope; farmId: string };

function location(geometry: Geometry | null): string {
  if (!geometry) return 'غير معروف';
  if (geometry.type === 'Point') return `طول ${geometry.coordinates[0]}، عرض ${geometry.coordinates[1]}`;
  const line = geometry.type === 'LineString' ? geometry.coordinates : geometry.coordinates[0] as unknown[];
  return `${geometry.type === 'LineString' ? 'خط' : 'مضلع'} من ${line.length} نقطة`;
}

type Draft = { name: string; status: Status; parent: string; lon: string; lat: string; reason: string };
const EMPTY: Draft = { name: '', status: 'in_service', parent: '', lon: '', lat: '', reason: '' };
const draftOf = (asset: State): Draft => ({
  name: asset.name, status: asset.status, parent: asset.parent_asset_id ?? '', reason: '',
  ...(asset.geometry?.type === 'Point'
    ? { lon: String(asset.geometry.coordinates[0]), lat: String(asset.geometry.coordinates[1]) } : { lon: '', lat: '' }),
});

/** What the form says, or null while something is missing. A line or a polygon is kept as it is. */
function changeOf(draft: Draft, kept: Geometry | null): Change | null {
  const geometry = kept && kept.type !== 'Point' ? kept : point(draft.lon, draft.lat);
  if (!draft.name.trim() || !draft.reason.trim() || geometry === undefined) return null;
  return { name: draft.name.trim(), status: draft.status, parent_asset_id: draft.parent || null, geometry, reason: draft.reason.trim() };
}

function StateFields({ kind, draft, kept, assets, self, onChange }: {
  kind: Kind; draft: Draft; kept: Geometry | null; assets: Asset[]; self?: string; onChange: (next: Draft) => void;
}) {
  const set = (part: Partial<Draft>) => onChange({ ...draft, ...part });
  const parents = assets.filter(a => a.asset_id !== self && (a.status !== 'retired' || a.asset_id === draft.parent));
  const line = kind === 'main_line' || kind === 'road';
  return <>
    <label className="block">الاسم <input className={FIELD} value={draft.name} maxLength={120} onChange={e => set({ name: e.target.value })} /></label>
    <label className="block">الحالة <select className={FIELD} value={draft.status} onChange={e => set({ status: e.target.value as Status })}>
      {(Object.keys(STATUS) as Status[]).map(s => <option key={s} value={s}>{STATUS[s]}</option>)}</select></label>
    {draft.status === 'retired' && <p role="status">الأصل المتقاعد لا يُعدَّل بعد ذلك ولا يعود إلى الخدمة.</p>}
    <label className="block">يتبع <select className={FIELD} value={draft.parent} onChange={e => set({ parent: e.target.value })}>
      <option value="">لا يتبع أصلًا آخر</option>
      {draft.parent && !parents.some(a => a.asset_id === draft.parent) && <option value={draft.parent}>{draft.parent}</option>}
      {parents.map(a => <option key={a.asset_id} value={a.asset_id}>{KIND[a.kind]} · {a.name}</option>)}</select></label>
    {kept && kept.type !== 'Point' ? <p>الموقع محفوظ: {location(kept)}. لا يُعدَّل من هذه الشاشة.</p>
      : line ? <p>يُرسم مسار الخط أو الطريق على الخريطة، ولا يُدخَل من هذه الشاشة.</p>
        : <div className="flex flex-wrap gap-3">
          <label className="block">خط الطول <input className={FIELD} inputMode="decimal" dir="ltr" value={draft.lon} onChange={e => set({ lon: e.target.value })} /></label>
          <label className="block">خط العرض <input className={FIELD} inputMode="decimal" dir="ltr" value={draft.lat} onChange={e => set({ lat: e.target.value })} /></label>
          {point(draft.lon, draft.lat) === undefined && <p role="alert">اكتب الخطين معًا بالدرجات العشرية، أو اتركهما فارغين إن لم يُعرف الموقع.</p>}
        </div>}
    <label className="block">سبب التسجيل أو التعديل <textarea className={FIELD} value={draft.reason} maxLength={2000} onChange={e => set({ reason: e.target.value })} /></label>
  </>;
}

const isStored = (stored: Revision | undefined, change: Change, actor: string) => stored !== undefined &&
  stored.recorded_by === actor && stored.name === change.name && stored.status === change.status &&
  stored.parent_asset_id === change.parent_asset_id && stored.reason === change.reason &&
  JSON.stringify([stored.geometry?.type, stored.geometry?.coordinates]) === JSON.stringify([change.geometry?.type, change.geometry?.coordinates]);

function AssetDetail({ context, farmId, assetId, assets, writer }: Place & { assetId: string; assets: Asset[]; writer: boolean }) {
  const cache = useQueryClient();
  const path = farmPath(farmId) + '/' + encodeURIComponent(assetId);
  const key = ['farm-asset', context.scope, farmId, assetId, ...context.session.slice(1)];
  const query = useQuery({
    queryKey: key, enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<Detail>(context, path, signal),
  });
  const [draft, setDraft] = useState<Draft | null>(null);
  // What the draft was filled from: a change goes out on this revision, not on one read since.
  const [opened, setOpened] = useState<Detail | null>(null);
  const [saved, setSaved] = useState(false);
  const close = () => { setDraft(null); setSaved(true); };
  const revise = useMutation({
    mutationFn: (request: { change: Change; expected_revision: number }) =>
      sessionPost<Detail>(context, path + '/revisions', { ...request.change, expected_revision: request.expected_revision }),
    onSuccess: asset => { if (inspectionSessionMatches(context)) { cache.setQueryData(key, asset); close(); } },
    // Read again whatever the answer was: a change whose answer was lost may have been stored.
    onSettled: async () => {
      if (!inspectionSessionMatches(context)) return;
      await Promise.all([cache.invalidateQueries({ queryKey: key }),
        cache.invalidateQueries({ queryKey: ['farm-assets', context.scope, farmId] })]);
    },
  });
  if (query.isError && unread(query)) return <ReadFailed query={query}>تعذّر جلب الأصل</ReadFailed>;
  const asset = query.data;
  if (!asset) return <p>جارٍ جلب الأصل…</p>;
  const parent = assets.find(a => a.asset_id === asset.parent_asset_id);
  const latest = asset.as_built[asset.as_built.length - 1];
  const change = draft && changeOf(draft, opened?.geometry ?? null);
  // Whenever the asset is read: a change whose answer was lost, or that was refused as already changed when
  // sent again, is found among the revisions. A form that was typed in since is not closed for it.
  const sent = revise.isError ? revise.variables : undefined;
  const stored = !!sent && JSON.stringify(change) === JSON.stringify(sent.change) && isStored(
    asset.revisions.find(r => r.revision === sent.expected_revision + 1), sent.change, String(context.session[1]));
  const editing = stored ? null : draft;
  const moved = !!editing && !revise.isPending && asset.revision !== opened?.revision;
  return <div className="my-2 space-y-2 border-r-2 pr-3">
    {query.isError && <ReadFailed query={query}>تعذّر تحديث بيانات الأصل. المعروض آخر ما جُلب.</ReadFailed>}
    <p>الموقع: {location(asset.geometry)}{asset.parent_asset_id && <> · يتبع {parent?.name ?? asset.parent_asset_id}</>}</p>
    {asset.reference && <p>مرتبط بـ{REFERENCE[asset.reference.type] ?? asset.reference.type}: {asset.reference.current
      ? shown(asset.reference.current.name ?? asset.reference.current.asset_ref ?? asset.reference.id) : 'سجل لم يعد موجودًا'}</p>}
    <h4 className="font-semibold">التصميم</h4>
    {asset.designs.length === 0 && <p>لا تصميم محفوظًا لهذا الأصل.</p>}
    <ul>{asset.designs.map((d, i) => <li key={d.design.specification_id}>{d.source_reference} · {issued(d.observed_at)}
      {i === asset.designs.length - 1 && ' · الأحدث تسجيلًا'}: {Object.entries(d.quantities).map(([name, value], n) =>
        <span key={name}>{n > 0 && '؛'} <Quantity name={name} /> <span dir="ltr">{shown(value)}</span></span>)}</li>)}</ul>
    {asset.designs_truncated && <p role="status">تظهر أحدث مئة تصميم فقط.</p>}
    <AssetDesignEntry context={context} farmId={farmId} asset={asset} assetKey={key} />
    <h4 className="font-semibold">ما رُكّب فعلًا</h4>
    {latest ? <AsBuiltVersion version={latest} /> : <p>لم يُسجَّل ما رُكّب بعد.</p>}
    {asset.as_built.length > 1 && <details><summary>النسخ السابقة</summary>
      {asset.as_built.slice(0, -1).reverse().map(v => <AsBuiltVersion key={v.version} version={v} />)}
      {asset.as_built_truncated && <p role="status">تظهر أحدث مئة نسخة فقط.</p>}</details>}
    <details><summary>سجل التعديلات</summary><ol>{asset.revisions.map(r => <li key={r.revision}>
      {r.revision} · {r.name} · {STATUS[r.status]} · {r.reason} · {r.recorded_by} · {when(r.recorded_at)}</li>)}</ol>
      {asset.revisions_truncated && <p role="status">تظهر أحدث مئة تعديل فقط.</p>}</details>
    {writer && (editing || asset.status !== 'retired') && <button type="button" className={BUTTON} aria-expanded={!!editing} disabled={revise.isPending}
      onClick={() => { revise.reset(); setSaved(false); setOpened(asset); setDraft(editing ? null : draftOf(asset)); }}>تعديل بيانات الأصل</button>}
    {(saved || stored) && <p role="status">حُفظ التعديل.</p>}
    {editing && <form aria-label="تعديل الأصل" onSubmit={e => { e.preventDefault();
      if (change && opened && !moved) revise.mutate({ change, expected_revision: opened.revision }); }}>
      <fieldset disabled={revise.isPending} className="flex flex-col gap-2">
        <StateFields kind={asset.kind} draft={editing} kept={opened?.geometry ?? null} assets={assets} self={asset.asset_id} onChange={setDraft} />
        {moved && <p role="alert">تغيّر الأصل منذ فتح هذا التعديل. أغلقه وراجع حالته الآن قبل أي تعديل جديد.</p>}
        <button type="submit" className={BUTTON} disabled={!change || moved}>حفظ التعديل</button>
      </fieldset></form>}
    {revise.isError && !stored && <p role="alert">{refusal(revise.error)}</p>}
  </div>;
}

const REFERENCES_OF: Record<Kind, string[]> = {
  well: ['well', 'hydraulic_node'], pump: ['equipment', 'pump', 'hydraulic_node'], pivot: ['equipment', 'machine', 'hydraulic_node'],
  valve: ['equipment', 'hydraulic_node'], tank: ['equipment', 'hydraulic_node'], main_line: [], road: [], building: [],
};

// One id per request as written, for as long as the card is on the page: a registration whose answer
// was lost is the same one when it is written again.
type Requests = Map<string, string>;
// The ids of the irrigation register; an equipment id is chosen from the list.
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
// Undefined until the equipment was read: that is not a farm without equipment.
type EquipmentRead = { equipment?: Equipment[]; equipmentFailed?: boolean };
function RegisterAsset({ context, farmId, assets, equipment, equipmentFailed, requests, onDone }: Place & EquipmentRead & {
  assets: Asset[]; requests: Requests; onDone: (asset: Detail) => void;
}) {
  const cache = useQueryClient();
  const [kind, setKind] = useState<Kind>('pump');
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [type, setType] = useState('');
  const [id, setId] = useState('');
  const change = changeOf(kind === 'main_line' || kind === 'road' ? { ...draft, lon: '', lat: '' } : draft, null);
  const linked = !type || (type === 'equipment' ? !!id : UUID.test(id));
  const register = useMutation({
    mutationFn: async (state: Change) => {
      const body = { ...state, kind, reference: type ? { type, id } : null };
      const content = JSON.stringify([context.session, farmId, body]);
      const client_operation_id = requests.get(content) ?? crypto.randomUUID();
      requests.set(content, client_operation_id);
      const asset = await sessionPost<Detail>(context, farmPath(farmId), { ...body, client_operation_id });
      requests.delete(content);
      return asset;
    },
    onSuccess: asset => { if (inspectionSessionMatches(context)) onDone(asset); },
    onSettled: () => {
      if (inspectionSessionMatches(context)) void cache.invalidateQueries({ queryKey: ['farm-assets', context.scope, farmId] });
    },
  });
  return <form aria-label="تسجيل أصل" className="my-2 border-r-2 pr-3" onSubmit={e => { e.preventDefault(); if (change && linked) register.mutate(change); }}>
    <fieldset disabled={register.isPending} className="flex flex-col gap-2">
      <label className="block">نوع الأصل <select className={FIELD} value={kind} onChange={e => { setKind(e.target.value as Kind); setType(''); setId(''); }}>
        {(Object.keys(KIND) as Kind[]).map(k => <option key={k} value={k}>{KIND[k]}</option>)}</select></label>
      <StateFields kind={kind} draft={draft} kept={null} assets={assets} onChange={setDraft} />
      {REFERENCES_OF[kind].length > 0 && <>
        <label className="block">السجل الموجود لهذا الأصل <select className={FIELD} value={type} onChange={e => { setType(e.target.value); setId(''); }}>
          <option value="">لا سجل له</option>
          {REFERENCES_OF[kind].map(r => <option key={r} value={r}>{REFERENCE[r]}</option>)}</select></label>
        <p>لا يُضاف هذا الربط ولا يُغيَّر بعد التسجيل.</p></>}
      {type === 'equipment' && <label className="block">المعدّة <select className={FIELD} value={id} onChange={e => setId(e.target.value)}>
        <option value="">{equipment ? equipment.length ? 'اختر المعدّة' : 'لا معدّات مسجلة'
          : equipmentFailed ? 'تعذّر جلب المعدّات' : 'جارٍ جلب المعدّات…'}</option>
        {(equipment ?? []).map(q => <option key={q.equipment_id} value={q.equipment_id}>{q.name}</option>)}</select></label>}
      {type && type !== 'equipment' && <label className="block">معرّف السجل <input className={FIELD} dir="ltr" value={id} maxLength={50}
        onChange={e => setId(e.target.value.trim())} />
        {id && !linked && <span role="alert">المعرّف ليس بصيغة سجل الري: 8-4-4-4-12 خانة، أرقام وحروف من a إلى f.</span>}</label>}
      <button type="submit" className={BUTTON} disabled={!change || !linked}>تسجيل الأصل</button>
    </fieldset>
    {register.isError && <p role="alert">{refusal(register.error)}</p>}
  </form>;
}

function FarmRegister({ context, farmId, requests, ...equipment }: Place & EquipmentRead & { requests: Requests }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [added, setAdded] = useState<string | null>(null);
  const list = useQuery({
    queryKey: ['farm-assets', context.scope, farmId, ...context.session.slice(1)],
    enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<{ assets: Asset[]; truncated: boolean }>(context, farmPath(farmId) + '?limit=500', signal),
  });
  const writer = ['owner', 'manager'].includes(normalizeRole(context.session[2]));
  if (list.isError && unread(list)) return <ReadFailed query={list}>تعذّر جلب أصول المزرعة</ReadFailed>;
  if (!list.data) return <p>جارٍ جلب أصول المزرعة…</p>;
  const { assets, truncated } = list.data;
  return <div className="space-y-2">
    {list.isError && <ReadFailed query={list}>تعذّر تحديث قائمة الأصول. المعروض آخر ما جُلب.</ReadFailed>}
    {assets.length === 0 && <p>لا أصول مسجلة لهذه المزرعة.</p>}
    <ul className="space-y-2">{assets.map(a => <li key={a.asset_id}>
      <button type="button" className="underline" aria-expanded={selected === a.asset_id}
        onClick={() => setSelected(selected === a.asset_id ? null : a.asset_id)}>{a.name}</button>
      <span> · {KIND[a.kind]} · {STATUS[a.status]} · {a.as_built_version ? `سُجّل ما رُكّب (نسخة ${a.as_built_version})` : 'لم يُسجَّل ما رُكّب'}</span>
      {selected === a.asset_id && <AssetDetail key={a.asset_id} context={context} farmId={farmId} assetId={a.asset_id} assets={assets} writer={writer} />}
    </li>)}</ul>
    {truncated && <p role="status">تظهر أول 500 أصل فقط.</p>}
    {writer && <button type="button" className={BUTTON} aria-expanded={adding} onClick={() => { setAdded(null); setAdding(!adding); }}>أصل جديد</button>}
    {added !== null && <p role="status">سُجّل الأصل: {added}.</p>}
    {writer && adding && <RegisterAsset context={context} farmId={farmId} assets={assets} {...equipment} requests={requests}
      onDone={asset => { setAdding(false); setAdded(asset.name); setSelected(asset.asset_id); }} />}
  </div>;
}

function Farms({ context, requests, ...equipment }: EquipmentRead & { context: InspectionScope; requests: Requests }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  if (farms.isError && !farms.data) return <p role="alert">تعذّر جلب المزارع</p>;
  if (!farms.data) return <p>جارٍ جلب المزارع…</p>;
  if (farms.data.length === 0) return <p>لا مزارع مسجلة.</p>;
  const farmId = chosen || (farms.data.length === 1 ? farms.data[0].farm_id : '');
  return <>
    <label className="block">المزرعة <select className={FIELD} value={farmId} onChange={e => setChosen(e.target.value)}>
      <option value="">اختر المزرعة</option>
      {farms.data.map(f => <option key={f.farm_id} value={f.farm_id}>{f.name}</option>)}</select></label>
    {farmId && <FarmRegister key={farmId} context={context} farmId={farmId} {...equipment} requests={requests} />}
  </>;
}

/** The farm's infrastructure (ADR-0057): what each asset is, what was designed for it and what an
 *  approved inspection measured as installed. */
export function FarmAssets(equipment: EquipmentRead) {
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const [open, setOpen] = useState(false);
  const requests = useRef<Requests>(new Map());
  const context = inspectionScope(session, token);
  if (!context) return null;
  return <section aria-label="أصول المزرعة" className="space-y-2 text-sm">
    <button type="button" className="underline" aria-expanded={open} onClick={() => setOpen(!open)}>
      أصول المزرعة: الآبار والمضخات والرشاشات والخطوط والمباني</button>
    {open && <Farms key={JSON.stringify(context.session)} context={context} {...equipment} requests={requests.current} />}
  </section>;
}

export default FarmAssets;
