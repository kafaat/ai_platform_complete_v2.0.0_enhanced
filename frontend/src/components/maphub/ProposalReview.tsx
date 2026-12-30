import { useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router';
import { canAccess } from '../../lib/permissions';
import { useAuthStore } from '../../hooks/useAuth';

type Row = Record<string, unknown>;
type Geometry = {type: 'Polygon' | 'MultiPolygon'; coordinates: unknown[]};
export type ProposalRead = {
  tool: 'generate_productivity_zones' | 'plan_soil_sampling';
  params: Row & {field_id: string};
};
export type FollowProposal = (question: string, call: ProposalRead) => boolean;

export function isObject(value: unknown): value is Row {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}
export function proposalRows(value: unknown) {
  return Array.isArray(value) && value.every(isObject) ? value as Row[] : [];
}
export function validSamplePosition(p: unknown): p is [number, number] {
  return Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)
    && Math.abs(p[0]) <= 180 && Math.abs(p[1]) <= 90;
}
function polygon(coords: unknown) {
  return Array.isArray(coords) && coords.length > 0 && coords.every(ring =>
    Array.isArray(ring) && ring.length >= 4 && ring.every(validSamplePosition)
    && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1]
    && new Set(ring.map(p => p.join(','))).size >= 3);
}
function outline(g: unknown): g is Geometry {
  return isObject(g) && Array.isArray(g.coordinates) && g.coordinates.length > 0
    && (g.type === 'Polygon' ? polygon(g.coordinates) : g.type === 'MultiPolygon' && g.coordinates.every(polygon));
}
function reviewFeatures(rows: Row[], kind: 'zones' | 'samples', fieldId: string) {
  const features = rows.map(row => {
    const point = isObject(row.point) && validSamplePosition(row.point.coordinates)
      ? {type: 'Point', coordinates: row.point.coordinates} : null;
    const geometry = kind === 'samples' ? point : outline(row.geometry)
      ? {type: row.geometry.type, coordinates: row.geometry.coordinates} : null;
    if (!geometry) return null;
    const {sample_id, zone_id, productivity_class} = row;
    return {type: 'Feature', geometry, properties: {field_id: fieldId, sample_id, zone_id, productivity_class, status: 'draft'}};
  });
  if (features.some(f => !f)) return null;
  return {type: 'FeatureCollection', features};
}

function downloadDraft(data: object, kind: string) {
  const link = document.createElement('a');
  const url = URL.createObjectURL(new Blob([JSON.stringify(data)], {type: 'application/geo+json'}));
  link.href = url;
  link.download = 'sahool-' + kind + '-draft.geojson';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

type Actions = {
  hide: () => void;
  draft?: () => void;
  sample?: () => void;
  zone?: (row: {geometry?: unknown}) => void;
  edit?: (row: {geometry?: unknown}) => void;
  prescriptions?: () => void;
  lab?: () => void;
};
type Props = {
  kind: 'boundary' | 'zones' | 'samples' | 'vra';
  rows: Row[];
  fieldId?: string;
  follow?: FollowProposal;
  children: (actions: Partial<Actions>) => ReactNode;
};

// Each instance belongs to one reply, one field and one proposal. Never forward
// server-suggested tool names, rates, permissions or approval identities.
export function ProposalReview({kind, rows, fieldId, follow, children}: Props) {
  const role = useAuthStore(s => s.user?.role);
  const navigate = useNavigate();
  const [hidden, setHidden] = useState(false);
  const [review, setReview] = useState<'zones' | 'samples' | null>(null);
  const [editing, setEditing] = useState(false);
  const [boundary, setBoundary] = useState('');
  if (!fieldId || !rows.length) return <>{children({})}</>;
  if (hidden) return (
    <p role="status">أخفيت المقترح محليًا دون تعديل السجل. <button type="button" className="underline"
      onClick={() => setHidden(false)}>استعادة العرض</button></p>
  );
  const draft = kind === 'zones' || kind === 'samples' ? reviewFeatures(rows, kind, fieldId) : null;
  const zones = rows.map(({zone_id, geometry, productivity_class, area_ha}) => ({
    zone_id, productivity_class, area_ha,
    geometry: outline(geometry) ? {type: geometry.type, coordinates: geometry.coordinates} : undefined,
  }));
  const canSample = kind === 'zones' && !!draft && zones.every(z => typeof z.zone_id === 'string' && z.zone_id.trim())
    && new Set(zones.map(z => z.zone_id)).size === zones.length;
  const openBoundary = (row: {geometry?: unknown}, editable = false) => {
    setEditing(editable);
    setBoundary(JSON.stringify(row.geometry ?? {}, null, 2));
    setReview('zones');
  };
  let shape: unknown;
  if (review === 'zones') {
    try { shape = JSON.parse(boundary); } catch { /* Show feedback while editing. */ }
  }
  const confirm = () => {
    if (!follow || !review) return;
    if (review === 'zones' && outline(shape) && shape.type === 'Polygon') {
      const geometry = {type: shape.type, coordinates: shape.coordinates};
      if (follow('قسّم الحدود المراجعة إلى مناطق إنتاجية دون حفظ.', {
        tool: 'generate_productivity_zones', params: {field_id: fieldId, boundary: geometry},
      })) setReview(null);
    } else if (review === 'samples' && canSample) {
      if (follow('اقترح نقاط عينات تربة للمناطق المعروضة دون حفظ.', {
        tool: 'plan_soil_sampling', params: {field_id: fieldId, zones, sampling_strategy: 'zone'},
      })) setReview(null);
    }
  };
  return <div className="space-y-2">
    {children({
      hide: () => { setReview(null); setHidden(true); },
      draft: draft ? () => downloadDraft(draft, kind) : undefined,
      sample: canSample && follow ? () => setReview('samples') : undefined,
      zone: follow && rows.every(r => outline(r.geometry) && r.geometry.type === 'Polygon') ? openBoundary : undefined,
      edit: follow ? row => openBoundary(row, true) : undefined,
      prescriptions: canAccess(role, 'prescriptions')
        ? () => navigate('/health/prescriptions', {state: {fieldId}}) : undefined,
      lab: canAccess(role, 'lab-sampling')
        ? () => navigate('/health/lab-sampling', {state: {fieldId}}) : undefined,
    })}
    <p className="text-xs text-slate-600">مسوّدة للحقل {fieldId}. لم يُحفظ المقترح أو يُعتمد. فتح صفحة أخرى يمرّر الحقل فقط.</p>
    {review && <div role="group" aria-label="مراجعة التحليل" className="rounded-xl border bg-white p-3 space-y-2">
      {review === 'zones' ? <>
        <label className="block">{editing ? 'تعديل حدود التحليل المؤقتة' : 'معاينة حدود التحليل'} (GeoJSON)
          <textarea dir="ltr" className="w-full rounded border p-2 font-mono text-xs" value={boundary} readOnly={!editing}
            rows={6} onChange={event => setBoundary(event.target.value)} />
        </label>
        {(!outline(shape) || shape.type !== 'Polygon') &&
          <p role="alert">أدخل مضلعًا مغلقًا بإحداثيات طول وعرض صالحة.</p>}
      </> : <p>تخطيط عينات للمناطق المعروضة ({zones.length}) في الحقل {fieldId}؟</p>}
      <div className="flex flex-wrap gap-3">
        <button type="button" className="rounded-lg bg-emerald-700 text-white p-2 disabled:opacity-50"
          disabled={!follow || (review === 'zones' && (!outline(shape) || shape.type !== 'Polygon'))}
          onClick={confirm}>إرسال للتحليل فقط</button>
        <button type="button" onClick={() => setReview(null)}>إلغاء</button>
      </div>
    </div>}
  </div>;
}
