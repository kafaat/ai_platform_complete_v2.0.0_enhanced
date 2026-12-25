import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { BUTTON, FIELD, QUANTITY, amount, refused, type Detail } from '../lib/farmAssets';
import { inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { refusalCode, sessionGet, sessionPost } from '../lib/sessionRequests';
import { Quantity } from './AsBuiltVersion';

type FieldRow = { field_id: string; farm_id: string; name_ar: string };
type AssetDesign = { newer_design_exists: boolean };

// What sahool-platform's design record answers with, in the words of this form.
const DESIGN_REFUSAL: Record<string, string> = {
  design_not_for_asset: 'سجل الري يضع هذا الأصل في حقل آخر. اختر حقله.',
  asset_not_found: 'هذا الأصل ليس في مزرعة الحقل المختار.',
  field_not_found: 'لم يُعثر على الحقل المختار.',
  asset_register_not_migrated: 'سجل الأصول غير مفعّل على الخادم بعد.',
};

function designRefusal(error: unknown): string {
  const response = (error as { response?: { status?: number; data?: { detail?: { error?: unknown } } } })?.response;
  const code = refusalCode(error) ?? response?.data?.detail?.error;
  if (typeof code === 'string' && DESIGN_REFUSAL[code]) return DESIGN_REFUSAL[code];
  return refused({ response: { data: { detail: code } } })
    ?? (response?.status === 422 ? 'لم يُحفظ: في النموذج قيمة لا يقبلها السجل.'
      : 'تعذّر تأكيد الحفظ. إعادة الإرسال بالبيانات نفسها لا تكرّر التصميم.');
}

/** A quantity a drawing can state: above zero, and an efficiency is a part of one. */
function stated(name: string, text: string): number | null | undefined {
  const value = amount(text);
  return typeof value === 'number' && (value <= 0 || (name === 'application_efficiency' && value > 1)) ? undefined : value;
}

const today = () => {
  const now = new Date();
  return [now.getFullYear(), now.getMonth() + 1, now.getDate()].map(n => String(n).padStart(2, '0')).join('-');
};

function DesignForm({ context, farmId, asset, assetKey, onDone }: Props & { onDone: (design: AssetDesign) => void }) {
  const cache = useQueryClient();
  const fields = useQuery({
    queryKey: ['asset-design-fields', context.scope, ...context.session.slice(1)],
    enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => sessionGet<FieldRow[]>(context, '/api/v1/fields?include_geometry=false', signal),
  });
  const [chosen, setChosen] = useState('');
  const [source, setSource] = useState('');
  const [issued, setIssued] = useState('');
  const [values, setValues] = useState<Record<string, string>>({});
  const own = (fields.data ?? []).filter(f => f.farm_id === farmId);
  const fieldId = chosen || (own.length === 1 ? own[0].field_id : '');
  const typed = Object.keys(QUANTITY).map(name => [name, stated(name, values[name] ?? '')] as const);
  const quantities = Object.fromEntries(typed.filter(([, value]) => typeof value === 'number'));
  const complete = !!fieldId && source.trim().length >= 3 && !!issued && issued <= today() &&
    typed.every(([, value]) => value !== undefined) && Object.keys(quantities).length > 0;
  const save = useMutation({
    mutationFn: () => sessionPost<AssetDesign>(context, '/api/v1/irrigation/engineering/commissioning/certificates', {
      record: 'asset_design', asset_id: asset.asset_id, field_id: fieldId, quantities,
      source_reference: source.trim(), observed_at: issued + 'T00:00:00Z',
    }),
    onSuccess: design => { if (inspectionSessionMatches(context)) onDone(design); },
    onSettled: async () => { if (inspectionSessionMatches(context)) await cache.invalidateQueries({ queryKey: assetKey }); },
  });
  if (fields.isError) return <p role="alert">تعذّر جلب حقول المزرعة</p>;
  if (!fields.data) return <p>جارٍ جلب حقول المزرعة…</p>;
  if (own.length === 0) return <p>لا حقول في هذه المزرعة. يُحفظ التصميم لحقل يخدمه الأصل.</p>;
  return <form aria-label="إدخال تصميم" onSubmit={e => { e.preventDefault(); if (complete) save.mutate(); }}>
    <fieldset disabled={save.isPending} className="flex flex-col gap-2">
      <p>اكتب ما يذكره المخطط فقط. الخانة الفارغة تعني أن المخطط لا يذكرها.</p>
      <label className="block">الحقل الذي يخدمه الأصل <select className={FIELD} value={fieldId} onChange={e => setChosen(e.target.value)}>
        <option value="">اختر الحقل</option>
        {own.map(f => <option key={f.field_id} value={f.field_id}>{f.name_ar}</option>)}</select></label>
      <label className="block">المخطط أو الوثيقة <input className={FIELD} value={source} maxLength={500} onChange={e => setSource(e.target.value)} /></label>
      <label className="block">تاريخ إصدار المخطط <input className={FIELD} type="date" max={today()} value={issued} onChange={e => setIssued(e.target.value)} /></label>
      {issued > today() && <p role="alert">تاريخ الإصدار لا يكون في المستقبل.</p>}
      {typed.map(([name, value]) => <label key={name} className="block"><Quantity name={name} />
        <input className={FIELD} inputMode="decimal" dir="ltr" value={values[name] ?? ''}
          onChange={e => setValues({ ...values, [name]: e.target.value })} />
        {value === undefined && <span role="alert">{name === 'application_efficiency'
          ? 'اكتب كسرًا أكبر من 0 ولا يزيد على 1، أو اترك الخانة فارغة.' : 'اكتب رقمًا أكبر من 0، أو اترك الخانة فارغة.'}</span>}</label>)}
      <button type="submit" className={BUTTON} disabled={!complete}>حفظ التصميم</button>
    </fieldset>
    {save.isError && <p role="alert">{designRefusal(save.error)}</p>}
  </form>;
}

type Props = { context: InspectionScope; farmId: string; asset: Detail; assetKey: unknown[] };

/** Entering what a drawing states for an asset (ADR-0057), for its as-built to be compared with. */
export function AssetDesignEntry(props: Props) {
  const { context, asset } = props;
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState<AssetDesign | null>(null);
  if (!['owner', 'manager', 'agronomist'].includes(normalizeRole(context.session[2]))
    || asset.status === 'retired' || asset.kind === 'road' || asset.kind === 'building') return null;
  return <>
    <button type="button" className={BUTTON} aria-expanded={open} onClick={() => { setSaved(null); setOpen(!open); }}>إدخال تصميم</button>
    {saved && <p role="status">{saved.newer_design_exists
      ? 'هذا التصميم محفوظ من قبل، وسُجّل بعده تصميم أحدث يبقى هو المعتمد في المقارنة.' : 'حُفظ التصميم.'}</p>}
    {open && <DesignForm {...props} onDone={design => { setSaved(design); setOpen(false); }} />}
  </>;
}

export default AssetDesignEntry;
