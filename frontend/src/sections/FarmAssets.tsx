import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useFarms } from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { refusalCode, sessionGet, sessionPost, western } from '../lib/sessionRequests';
import type { Equipment } from '../services/api';

const KIND = {
  well: 'بئر', pump: 'مضخة', pivot: 'رشاش محوري', valve: 'صمام', tank: 'خزان',
  main_line: 'خط رئيسي', road: 'طريق', building: 'مبنى',
};
const STATUS = {
  planned: 'مخطط', under_construction: 'قيد الإنشاء', in_service: 'في الخدمة',
  out_of_service: 'خارج الخدمة', retired: 'متقاعد',
};
type Kind = keyof typeof KIND;
type Status = keyof typeof STATUS;
type Geometry = { type: 'Point' | 'LineString' | 'Polygon'; coordinates: unknown[] };
type State = { name: string; status: Status; parent_asset_id: string | null; geometry: Geometry | null };
type Asset = State & { asset_id: string; kind: Kind; revision: number; as_built_version: number | null };
type Revision = State & { revision: number; reason: string; recorded_by: string; recorded_at: string };
type Row = {
  key: string; design?: unknown; as_built?: unknown; difference?: number; difference_pct?: number | null; offset_m?: number;
  status: 'matches' | 'differs' | 'as_built_unknown' | 'design_unknown' | 'not_in_design' | 'register_unknown';
};
type AsBuilt = {
  version: number; comparison: Row[]; difference_reason: string | null; design_specification_id: string | null;
  design_relation: 'same_field' | 'not_checkable' | null; newer_design_exists: boolean;
  measurements: Record<string, { unit: string | null }>; recorded_by: string; recorded_at: string;
  design_comparison: { result: string; measured: number; compared: number };
};
type Design = {
  design: { specification_id: string }; quantities: Record<string, unknown>; source_reference: string; observed_at: string;
};
type Detail = Omit<Asset, 'as_built_version'> & {
  reference: { type: string; id: string; current: Record<string, unknown> | null } | null;
  revisions: Revision[]; revisions_truncated: boolean; designs: Design[]; designs_truncated: boolean;
  as_built: AsBuilt[]; as_built_truncated: boolean;
};
type Change = State & { reason: string };

// The keys asset designs use (sahool-platform, DesignQuantities); the name fixes the unit.
const QUANTITY: Record<string, [string, string]> = {
  flow_lps: ['التدفق', 'ل/ث'], pressure_bar: ['الضغط', 'بار'], power_kw: ['القدرة', 'ك.واط'], length_m: ['الطول', 'م'],
  depth_m: ['العمق', 'م'], internal_diameter_mm: ['القطر الداخلي', 'مم'], volume_m3: ['الحجم', 'م³'],
  irrigated_area_ha: ['المساحة المروية', 'هـ'], application_efficiency: ['كفاءة الإضافة', 'من 1'],
};
const COMPARED: Record<Row['status'], string> = {
  matches: 'مطابق', differs: 'مختلف', as_built_unknown: 'لم يُقَس', design_unknown: 'التصميم لا يذكر قيمته',
  not_in_design: 'ليس في التصميم', register_unknown: 'لا موقع مسجلًا للمقارنة',
};
const RESULT: Record<string, string> = {
  no_design: 'سُجّل بلا تصميم محفوظ، فلم يُقارَن بشيء.',
  nothing_compared: 'لا شيء مما قيس مذكور في التصميم، فلم تُقارَن أي كمية.',
  differs: 'ما رُكّب يختلف عن التصميم.',
  some_compared_match: 'ما أمكنت مقارنته مطابق، وبعض ما قيس لا يذكره التصميم.',
  all_compared_match: 'كل ما قيس مطابق للتصميم.',
};
const REFERENCE: Record<string, string> = {
  equipment: 'معدّة', well: 'بئر في سجل الري', pump: 'مضخة في سجل الري', machine: 'آلة ري', hydraulic_node: 'عقدة هيدروليكية',
};
// The names field-management-service and v320's guards answer with.
const REFUSAL: Record<string, string> = {
  asset_revision_conflict: 'تغيّر الأصل منذ فتحه. راجع حالته الآن ثم أعد التعديل.',
  asset_retired: 'الأصل متقاعد، ولا يُعدَّل.',
  asset_parent_retired: 'الأصل الأعلى متقاعد. اختر غيره.',
  asset_parent_cycle: 'لا يصح أن يتبع الأصل أصلًا يتبعه.',
  asset_reference_already_registered: 'هذا السجل مرتبط بأصل آخر غير متقاعد.',
  asset_reference_kind_mismatch: 'السجل المرتبط من نوع آخر.',
  asset_reference_other_farm: 'السجل المرتبط لمزرعة أخرى.',
  asset_reference_farm_unknown: 'مزرعة السجل المرتبط غير معروفة.',
  reference_not_found: 'لم يُعثر على السجل المرتبط أو الأصل الأعلى.',
  geometry_type_not_for_this_asset: 'شكل الموقع لا يناسب هذا النوع.',
  farm_not_found: 'المزرعة غير موجودة.',
  farm_access_denied: 'لا صلاحية لك على هذه المزرعة.',
  permission_denied: 'دورك لا يسمح بهذا الإجراء.',
  account_inactive_or_role_changed: 'حسابك موقوف أو تغيّر دوره. سجّل الدخول من جديد.',
};
const refused = (error: unknown): string | undefined => REFUSAL[refusalCode(error) ?? ''];
const refusal = (error: unknown) => refused(error) ?? 'تعذّر تأكيد الحفظ. راجع السجل قبل المحاولة مجددًا.';

const FIELD = 'mt-1 block w-full max-w-md rounded border bg-white px-2 py-1';
const BUTTON = 'self-start rounded border px-3 py-1 disabled:opacity-50';
const when = (value: string) => new Date(value).toLocaleString('ar');
const farmPath = (farmId: string) => '/api/v1/field-tasks/farms/' + encodeURIComponent(farmId) + '/assets';
const shown = (value: unknown) => value === null || value === undefined ? '—'
  : typeof value === 'number' ? String(Number(value.toPrecision(7))) : String(value);

type Place = { context: InspectionScope; farmId: string };

function location(geometry: Geometry | null): string {
  if (!geometry) return 'غير معروف';
  if (geometry.type === 'Point') return `طول ${geometry.coordinates[0]}، عرض ${geometry.coordinates[1]}`;
  const line = geometry.type === 'LineString' ? geometry.coordinates : geometry.coordinates[0] as unknown[];
  return `${geometry.type === 'LineString' ? 'خط' : 'مضلع'} من ${line.length} نقطة`;
}

/** The point as typed: a geometry, null for "not known", undefined while it is not a place on Earth. */
function point(lon: string, lat: string): Geometry | null | undefined {
  const [x, y] = [western(lon), western(lat)];
  if (!x && !y) return null;
  const at = [x, y].map(text => /^-?\d{1,3}(\.\d+)?$/.test(text) ? Number(text) : NaN);
  return Math.abs(at[0]) <= 180 && Math.abs(at[1]) <= 90 ? { type: 'Point', coordinates: at } : undefined;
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

function Quantity({ name, unit }: { name: string; unit?: string | null }) {
  if (name === 'geometry') return <>الموقع</>;
  const known = QUANTITY[name];
  return known ? <>{known[0]} ({known[1]})</> : <><code dir="ltr" className="break-all">{name}</code>{unit && <> ({unit})</>}</>;
}

function AsBuiltVersion({ version }: { version: AsBuilt }) {
  const { design_comparison: found } = version;
  return <div className="space-y-1">
    <p><strong>{RESULT[found.result] ?? 'نتيجة المقارنة غير معروفة.'}</strong> قورن {found.compared} من {found.measured} كميات قيست.</p>
    {version.newer_design_exists && <p role="status">سُجّل تصميم أحدث بعد هذه المقارنة.</p>}
    {version.design_relation === 'not_checkable' && <p role="status">لا سجل يثبت أن التصميم لحقل هذا الأصل.</p>}
    <div className="overflow-x-auto"><table className="text-right">
      <caption className="text-right">النسخة {version.version} · {when(version.recorded_at)} · سجّلها {version.recorded_by}</caption>
      <thead><tr>{['الكمية', 'التصميم', 'المركّب', 'النتيجة'].map(h => <th key={h} scope="col" className="px-1 sm:px-2">{h}</th>)}</tr></thead>
      <tbody>{version.comparison.map(row => <tr key={row.key} className="align-top">
        <th scope="row" className="px-1 font-normal sm:px-2"><Quantity name={row.key} unit={version.measurements[row.key]?.unit} /></th>
        <td className="px-1 sm:px-2" dir="ltr">{row.key === 'geometry' ? '' : shown(row.design)}</td>
        <td className="px-1 sm:px-2" dir="ltr">{row.key === 'geometry' ? '' : shown(row.as_built)}</td>
        <td className="px-1 sm:px-2">{COMPARED[row.status] ?? row.status}
          {row.difference !== undefined && <> · الفرق <span dir="ltr">{shown(row.difference)}</span>
            {row.difference_pct != null && <> (<span dir="ltr">{row.difference_pct.toFixed(1)}%</span>)</>}</>}
          {row.offset_m !== undefined && <> · يبعد {shown(row.offset_m)} م عن الموقع المسجل</>}</td>
      </tr>)}</tbody></table></div>
    {version.difference_reason && <p>سبب الاختلاف: {version.difference_reason}</p>}
  </div>;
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
  const revise = useMutation({
    mutationFn: (request: { change: Change; expected_revision: number }) =>
      sessionPost<Detail>(context, path + '/revisions', { ...request.change, expected_revision: request.expected_revision }),
    onSuccess: () => { if (inspectionSessionMatches(context)) setDraft(null); },
    // Read again whatever the answer was: a change whose answer was lost may have been stored.
    onSettled: async (_data, error, request) => {
      if (!inspectionSessionMatches(context)) return;
      await Promise.all([cache.invalidateQueries({ queryKey: key }),
        cache.invalidateQueries({ queryKey: ['farm-assets', context.scope, farmId] })]);
      const stored = error && refusalCode(error) === undefined && isStored(
        cache.getQueryData<Detail>(key)?.revisions.find(r => r.revision === request.expected_revision + 1),
        request.change, String(context.session[1]));
      if (stored && inspectionSessionMatches(context)) { setDraft(null); revise.reset(); }
    },
  });
  if (query.isError) return <p role="alert">{refused(query.error) ?? 'تعذّر جلب الأصل'}</p>;
  const asset = query.data;
  if (!asset) return <p>جارٍ جلب الأصل…</p>;
  const parent = assets.find(a => a.asset_id === asset.parent_asset_id);
  const latest = asset.as_built[asset.as_built.length - 1];
  const change = draft && changeOf(draft, asset.geometry);
  return <div className="my-2 space-y-2 border-r-2 pr-3">
    <p>الموقع: {location(asset.geometry)}{asset.parent_asset_id && <> · يتبع {parent?.name ?? asset.parent_asset_id}</>}</p>
    {asset.reference && <p>مرتبط بـ{REFERENCE[asset.reference.type] ?? asset.reference.type}: {asset.reference.current
      ? shown(asset.reference.current.name ?? asset.reference.current.asset_ref ?? asset.reference.id) : 'سجل لم يعد موجودًا'}</p>}
    <h4 className="font-semibold">التصميم</h4>
    {asset.designs.length === 0 && <p>لا تصميم محفوظًا لهذا الأصل.</p>}
    <ul>{asset.designs.map((d, i) => <li key={d.design.specification_id}>{d.source_reference} · {when(d.observed_at)}
      {i === asset.designs.length - 1 && ' · الأحدث تسجيلًا'}: {Object.entries(d.quantities).map(([name, value], n) =>
        <span key={name}>{n > 0 && '؛'} <Quantity name={name} /> <span dir="ltr">{shown(value)}</span></span>)}</li>)}</ul>
    {asset.designs_truncated && <p role="status">تظهر أحدث مئة تصميم فقط.</p>}
    <h4 className="font-semibold">ما رُكّب فعلًا</h4>
    {latest ? <AsBuiltVersion version={latest} /> : <p>لم يُسجَّل ما رُكّب بعد.</p>}
    {asset.as_built.length > 1 && <details><summary>النسخ السابقة</summary>
      {asset.as_built.slice(0, -1).reverse().map(v => <AsBuiltVersion key={v.version} version={v} />)}
      {asset.as_built_truncated && <p role="status">تظهر أحدث مئة نسخة فقط.</p>}</details>}
    <details><summary>سجل التعديلات</summary><ol>{asset.revisions.map(r => <li key={r.revision}>
      {r.revision} · {r.name} · {STATUS[r.status]} · {r.reason} · {r.recorded_by} · {when(r.recorded_at)}</li>)}</ol>
      {asset.revisions_truncated && <p role="status">تظهر أحدث مئة تعديل فقط.</p>}</details>
    {writer && asset.status !== 'retired' && <button type="button" className={BUTTON} aria-expanded={!!draft} disabled={revise.isPending}
      onClick={() => { revise.reset(); setDraft(draft ? null : draftOf(asset)); }}>تعديل بيانات الأصل</button>}
    {draft && <form aria-label="تعديل الأصل" onSubmit={e => { e.preventDefault();
      if (change) revise.mutate({ change, expected_revision: asset.revision }); }}>
      <fieldset disabled={revise.isPending} className="flex flex-col gap-2">
        <StateFields kind={asset.kind} draft={draft} kept={asset.geometry} assets={assets} self={asset.asset_id} onChange={setDraft} />
        <button type="submit" className={BUTTON} disabled={!change || query.isFetching}>حفظ التعديل</button>
      </fieldset></form>}
    {revise.isError && <p role="alert">{refusal(revise.error)}</p>}
  </div>;
}

const REFERENCES_OF: Record<Kind, string[]> = {
  well: ['well', 'hydraulic_node'], pump: ['equipment', 'pump', 'hydraulic_node'], pivot: ['equipment', 'machine', 'hydraulic_node'],
  valve: ['equipment', 'hydraulic_node'], tank: ['equipment', 'hydraulic_node'], main_line: [], road: [], building: [],
};

// One id per request as written, for as long as the card is on the page: a registration whose answer
// was lost is the same one when it is written again.
type Requests = Map<string, string>;
function RegisterAsset({ context, farmId, assets, equipment, requests, onDone }: Place & {
  assets: Asset[]; equipment: Equipment[]; requests: Requests; onDone: (asset: Detail) => void;
}) {
  const cache = useQueryClient();
  const [kind, setKind] = useState<Kind>('pump');
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [type, setType] = useState('');
  const [id, setId] = useState('');
  const change = changeOf(kind === 'main_line' || kind === 'road' ? { ...draft, lon: '', lat: '' } : draft, null);
  const linked = !type || /^[A-Za-z0-9_-]{1,50}$/.test(id);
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
        <option value="">{equipment.length ? 'اختر المعدّة' : 'لا معدّات مسجلة'}</option>
        {equipment.map(q => <option key={q.equipment_id} value={q.equipment_id}>{q.name}</option>)}</select></label>}
      {type && type !== 'equipment' && <label className="block">معرّف السجل <input className={FIELD} dir="ltr" value={id} maxLength={50}
        onChange={e => setId(e.target.value.trim())} /></label>}
      <button type="submit" className={BUTTON} disabled={!change || !linked}>تسجيل الأصل</button>
    </fieldset>
    {register.isError && <p role="alert">{refusal(register.error)}</p>}
  </form>;
}

function FarmRegister({ context, farmId, equipment, requests }: Place & { equipment: Equipment[]; requests: Requests }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const list = useQuery({
    queryKey: ['farm-assets', context.scope, farmId, ...context.session.slice(1)],
    enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<{ assets: Asset[]; truncated: boolean }>(context, farmPath(farmId) + '?limit=500', signal),
  });
  const writer = ['owner', 'manager'].includes(normalizeRole(context.session[2]));
  if (list.isError) return <p role="alert">{refused(list.error) ?? 'تعذّر جلب أصول المزرعة'}</p>;
  if (!list.data) return <p>جارٍ جلب أصول المزرعة…</p>;
  const { assets, truncated } = list.data;
  return <div className="space-y-2">
    {assets.length === 0 && <p>لا أصول مسجلة لهذه المزرعة.</p>}
    <ul className="space-y-2">{assets.map(a => <li key={a.asset_id}>
      <button type="button" className="underline" aria-expanded={selected === a.asset_id}
        onClick={() => setSelected(selected === a.asset_id ? null : a.asset_id)}>{a.name}</button>
      <span> · {KIND[a.kind]} · {STATUS[a.status]} · {a.as_built_version ? `سُجّل ما رُكّب (نسخة ${a.as_built_version})` : 'لم يُسجَّل ما رُكّب'}</span>
      {selected === a.asset_id && <AssetDetail key={a.asset_id} context={context} farmId={farmId} assetId={a.asset_id} assets={assets} writer={writer} />}
    </li>)}</ul>
    {truncated && <p role="status">تظهر أول 500 أصل فقط.</p>}
    {writer && <button type="button" className={BUTTON} aria-expanded={adding} onClick={() => setAdding(!adding)}>أصل جديد</button>}
    {writer && adding && <RegisterAsset context={context} farmId={farmId} assets={assets} equipment={equipment} requests={requests}
      onDone={asset => { setAdding(false); setSelected(asset.asset_id); }} />}
  </div>;
}

function Farms({ context, equipment, requests }: { context: InspectionScope; equipment: Equipment[]; requests: Requests }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  if (farms.isError) return <p role="alert">تعذّر جلب المزارع</p>;
  if (!farms.data) return <p>جارٍ جلب المزارع…</p>;
  if (farms.data.length === 0) return <p>لا مزارع مسجلة.</p>;
  const farmId = chosen || (farms.data.length === 1 ? farms.data[0].farm_id : '');
  return <>
    <label className="block">المزرعة <select className={FIELD} value={farmId} onChange={e => setChosen(e.target.value)}>
      <option value="">اختر المزرعة</option>
      {farms.data.map(f => <option key={f.farm_id} value={f.farm_id}>{f.name}</option>)}</select></label>
    {farmId && <FarmRegister key={farmId} context={context} farmId={farmId} equipment={equipment} requests={requests} />}
  </>;
}

/** The farm's infrastructure (ADR-0057): what each asset is, what was designed for it and what an
 *  approved inspection measured as installed. */
export function FarmAssets({ equipment }: { equipment: Equipment[] }) {
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const [open, setOpen] = useState(false);
  const requests = useRef<Requests>(new Map());
  const context = inspectionScope(session, token);
  if (!context) return null;
  return <section aria-label="أصول المزرعة" className="space-y-2 text-sm">
    <button type="button" className="underline" aria-expanded={open} onClick={() => setOpen(!open)}>
      أصول المزرعة: الآبار والمضخات والرشاشات والخطوط والمباني</button>
    {open && <Farms key={JSON.stringify(context.session)} context={context} equipment={equipment} requests={requests.current} />}
  </section>;
}

export default FarmAssets;
