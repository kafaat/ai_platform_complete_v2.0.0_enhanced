import { useEffect, useRef, useState } from 'react';
import L from 'leaflet';
import { GeoJSON, MapContainer } from 'react-leaflet';
import { kongApi } from '../../services/api';
import { getAuthScope } from '../../lib/authStorage';
import '../../lib/leafletSetup';
import SeedPlacementForm from './SeedPlacementForm';

interface ZoneProps {
  zone_id: string | null;
  zone_version: number | null;
  kind: string;
  status: string;
  reason?: string | null;
  unit: 'mm';
  advisory_only: true;
  operational_eligible: false;
  recommended_depth_mm: null;
  reference_range_mm: { min: number; max: number } | null;
  candidate_range_mm: { min: number; max: number } | null;
  message_ar?: string | null;
  source?: string | null;
  source_scope?: string | null;
}
interface Advisory extends GeoJSON.FeatureCollection<GeoJSON.Polygon | GeoJSON.MultiPolygon, ZoneProps> {
  field_id: string;
  season_id: string | null;
  crop_id: string | null;
  unit: 'mm';
  advisory_only: true;
  operational_eligible: false;
  reason?: string;
  zones_outside_season?: number;
}
interface FieldObservation {
  observation_id: string;
  property: string;
  value: number | string | null;
  unit: string | null;
  source_id: string | null;
  source_type: string | null;
  procedure_id: string | null;
  quality_status: string | null;
  observed_at: string | null;
  status: string;
  decision_eligible: false;
  custody_status?: string;
  physical_verification?: boolean;
}
interface FieldDepthContext {
  field_id: string;
  season_id: string;
  input_source: 'field_observations';
  operational_eligible: false;
  recommended_depth_mm: null;
  candidate_range_mm: null;
  reference_range_mm: { min: number; max: number } | null;
  source: string | null;
  source_scope?: string | null;
  field_context: { status: 'hold'; hold_reasons: string[]; hold_reasons_ar: string[]; observations: FieldObservation[] };
}
const TEXTURE_CLASSES = new Set(['sand', 'loam', 'silt', 'clay', 'sandy_loam', 'silty_loam',
  'clay_loam', 'loamy_sand', 'sandy_clay_loam', 'silty_clay_loam', 'sandy_clay', 'silty_clay']);
const nonblank = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;
// Without a zone the browser reads the time as this computer's own: refused, not guessed.
const instant = (value: unknown) => nonblank(value) && /T.*(Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value));
const CUSTODY: Record<string, string> = {
  authenticated_operator_report_unverified: 'بلاغ شخص مسجّل الدخول، لم يُتحقق منه في الحقل',
  legacy_report_unverified: 'سجل سابق لا يُعرف من أبلغ به، ولم يُتحقق منه في الحقل',
};
function validObservations(observations: FieldObservation[]): boolean {
  const ids = new Set<string>();
  return observations.every((obs) => {
    if (!obs || obs.decision_eligible !== false || !nonblank(obs.observation_id) || ids.has(obs.observation_id)
        || !['recorded_context', 'unverified_context'].includes(obs.status)) return false;
    ids.add(obs.observation_id);
    // A depth that claims to be verified, or a recorded one that is malformed, spoils the whole answer.
    if (obs.property === 'sowing_depth' && (obs.physical_verification !== false || !nonblank(obs.custody_status)
        || !Object.keys(CUSTODY).includes(obs.custody_status) || (obs.status === 'recorded_context' && !isRecordedDepth(obs)))) return false;
    if (obs.value === null) return true;
    if (obs.property === 'texture') return typeof obs.value === 'string' && obs.unit === 'class' && TEXTURE_CLASSES.has(obs.value);
    return typeof obs.value === 'number' && Number.isFinite(obs.value);
  });
}
function isRecordedDepth(obs: FieldObservation): boolean {
  return obs.property === 'sowing_depth' && obs.status === 'recorded_context' && obs.unit === 'mm'
    && typeof obs.value === 'number' && Number.isFinite(obs.value) && obs.value >= 0 && obs.value <= 300
    && obs.source_type === 'field' && nonblank(obs.source_id) && obs.procedure_id === 'manual-seed-placement.v1'
    && obs.quality_status === 'accepted' && instant(obs.observed_at);
}
const conditions: Record<string, string> = {
  soil_moisture: 'رطوبة التربة', soil_temperature: 'حرارة التربة',
  ec: 'ملوحة العجينة المشبعة', bulk_ec: 'التوصيل الكهربائي الظاهري',
};
const units: Record<string, string> = { vwc_pct: '% حجماً', available_pct: '% من الماء المتاح', degC: '°م', 'dS/m': 'dS/m' };
function validRange(range: ZoneProps['reference_range_mm']): boolean {
  return range === null || (typeof range === 'object' && typeof range.min === 'number'
    && typeof range.max === 'number' && Number.isFinite(range.min) && Number.isFinite(range.max)
    && range.min >= 0 && range.max > range.min && range.max <= 300);
}
function validPolygon(geometry: unknown): boolean {
  if (!geometry || typeof geometry !== 'object') return false;
  const { type, coordinates } = geometry as { type?: string; coordinates?: unknown };
  const polygons = type === 'Polygon' ? [coordinates] : type === 'MultiPolygon' ? coordinates : null;
  return Array.isArray(polygons) && polygons.length > 0 && polygons.every((polygon) =>
    Array.isArray(polygon) && polygon.length > 0 && polygon.every((ring) =>
      Array.isArray(ring) && ring.length >= 4 && ring.every((point) =>
        Array.isArray(point) && point.length === 2 && point.every((coord) => typeof coord === 'number' && Number.isFinite(coord))
        && point[0] >= -180 && point[0] <= 180 && point[1] >= -90 && point[1] <= 90)));
}
interface Assessment {
  zone_id: string;
  zone_version: number;
  moisture_from_mm: number;
  moisture_to_mm: number;
  seedbed_risk: 'unknown' | 'clear' | 'adverse';
}

const ROUTE = '/api/v1/gis/cloud-native/phase6/management-zones/generate';
const reasons: Record<string, string> = {
  excluded_area: 'منطقة استبعاد', unassigned_area: 'لا توجد منطقة إدارة مرسومة',
  missing_manual_assessment: 'لا يوجد تقييم ميداني لهذه المنطقة',
  missing_manual_moisture_interval: 'تقييم الرطوبة غير مكتمل',
  crop_context_unresolved: 'سياق المحصول أو الموسم غير محسوم',
  missing_field_boundary: 'حد الحقل غير متاح',
};

export default function SowingDepthZonesCard({ fieldId, seasonId, scope }: {
  fieldId: string; seasonId: string | null; scope: string;
}) {
  // MapHub keys this component by owner, field, season and drawing revision.
  const [result, setResult] = useState<Advisory | null>(null);
  const [saved, setSaved] = useState<Assessment[]>([]);
  const [zoneId, setZoneId] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [risk, setRisk] = useState<Assessment['seedbed_risk']>('unknown');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [revision, setRevision] = useState(0);
  const [fieldContext, setFieldContext] = useState<FieldDepthContext | null>(null);
  const [fieldBusy, setFieldBusy] = useState(false);
  const [fieldError, setFieldError] = useState(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const zones = result?.features.filter((f) => f.properties.kind === 'management-zone') ?? [];
  const chosen = zones.find((f) => f.properties.zone_id === zoneId)?.properties;

  async function readFieldContext() {
    if (!seasonId || fieldBusy || getAuthScope() !== scope) return;
    setFieldContext(null); setFieldBusy(true); setFieldError(false);
    try {
      const { data } = await kongApi.get<{ sowing_depth: FieldDepthContext }>(
        `/api/v1/fields/${encodeURIComponent(fieldId)}/seasons/${encodeURIComponent(seasonId)}/state`,
        { params: { include_sowing_depth: true } },
      );
      if (!alive.current || getAuthScope() !== scope) return;
      const depth = data.sowing_depth;
      if (!depth || depth.field_id !== fieldId || depth.season_id !== seasonId
          || depth.input_source !== 'field_observations' || depth.operational_eligible !== false || depth.recommended_depth_mm !== null
          || depth.candidate_range_mm !== null || !validRange(depth.reference_range_mm)
          || (depth.reference_range_mm !== null && !nonblank(depth.source))
          || depth.field_context?.status !== 'hold' || !Array.isArray(depth.field_context.hold_reasons)
          || !Array.isArray(depth.field_context.hold_reasons_ar)
          || depth.field_context.hold_reasons_ar.length !== depth.field_context.hold_reasons.length
          || !depth.field_context.hold_reasons_ar.every(nonblank)
          || !Array.isArray(depth.field_context.observations)
          || !validObservations(depth.field_context.observations)) {
        throw new Error('unexpected field advisory context');
      }
      setFieldContext(depth);
    } catch {
      if (alive.current && getAuthScope() === scope) setFieldError(true);
    } finally {
      if (alive.current && getAuthScope() === scope) setFieldBusy(false);
    }
  }

  async function screen(assessments: Assessment[]) {
    if (busy || getAuthScope() !== scope) return;
    setBusy(true); setError(false); setResult(null);
    try {
      const { data } = await kongApi.post<Advisory>(ROUTE, {
        mode: 'sowing-depth-advisory', field_id: fieldId, season_id: seasonId, assessments,
      });
      if (!alive.current || getAuthScope() !== scope) return;
      if (data.field_id !== fieldId || data.season_id !== seasonId || data.unit !== 'mm'
          || data.advisory_only !== true || data.operational_eligible !== false
          || data.type !== 'FeatureCollection' || !Array.isArray(data.features)
          || data.features.some((f) => !validPolygon(f.geometry) || f.properties.unit !== 'mm' || f.properties.advisory_only !== true
            || f.properties.operational_eligible !== false || f.properties.recommended_depth_mm !== null
            || !validRange(f.properties.reference_range_mm) || !validRange(f.properties.candidate_range_mm)
            || (f.properties.status !== 'advisory_candidate' && f.properties.candidate_range_mm !== null))) {
        throw new Error('unexpected spatial advisory context');
      }
      setSaved(assessments); setResult(data); setRevision((n) => n + 1);
    } catch {
      if (alive.current && getAuthScope() === scope) setError(true);
    } finally {
      if (alive.current && getAuthScope() === scope) setBusy(false);
    }
  }
  const a = from.trim() ? Number(from) : NaN;
  const b = to.trim() ? Number(to) : NaN;
  const valid = chosen && chosen.zone_version !== null && Number.isFinite(a) && Number.isFinite(b)
    && a >= 0 && b > a && b <= 1000;
  const renderMap = result && result.features.length > 0;
  const bounds = renderMap ? L.geoJSON(result).getBounds() : null;
  return (
    <section data-testid="sowing-depth-zones-card" className="rounded-xl border border-slate-400/40 p-3 space-y-3" dir="rtl">
      <h3 className="font-semibold">خريطة عمق البذر الاسترشادية</h3>
      <p className="text-xs">مناطق إدارة محفوظة ومقصوصة بحد الحقل؛ القياس بالملِّيمتر تحت سطح التربة. لا وصفة تنفيذ ولا عمق ضبط آلة.</p>
      <div className="rounded border p-2 space-y-2 text-xs">
        <p>سياق قياسات الحقل والموسم المسجّلة (قراءة فقط)</p>
        <button type="button" className="rounded border p-1" onClick={() => void readFieldContext()} disabled={!seasonId || fieldBusy}>
          {fieldBusy ? 'جارٍ قراءة الأدلة…' : 'قراءة الأدلة الحقلية'}
        </button>
        {!seasonId && <p>لا يوجد موسم نشط محدّد؛ لا يمكن ربط القياسات.</p>}
        {fieldError && <p role="alert">تعذّر قراءة الأدلة الحقلية. لا توجد نتيجة تشغيل.</p>}
        {fieldContext && <div role="status" className="space-y-1">
          <strong>حالة الحجب: لا عمق تشغيل مقترح.</strong>
          {fieldContext.reference_range_mm && <p>النطاق المرجعي: {fieldContext.reference_range_mm.min}–{fieldContext.reference_range_mm.max} مم</p>}
          {fieldContext.source && <p>المصدر: {fieldContext.source}</p>}
          {fieldContext.source_scope && <p>{fieldContext.source_scope}</p>}
          <ul>{fieldContext.field_context.hold_reasons_ar.map((reason) => <li key={reason}>{reason}</li>)}</ul>
          {fieldContext.field_context.observations.filter(isRecordedDepth).map((obs) => <p key={obs.observation_id}>
            عمق بذر مقيس — مسجّل (ليس توصية): {obs.value} مم{' · '}{CUSTODY[obs.custody_status ?? '']}
            {' · المصدر: '}{obs.source_id ?? '—'}{' · وقت الرصد: '}{obs.observed_at ?? '—'}
          </p>)}
          {fieldContext.field_context.observations
            .filter((obs) => obs.status === 'recorded_context' && obs.property in conditions && obs.value !== null)
            .filter((obs, i, all) => all.findIndex((o) => o.property === obs.property && o.source_type === obs.source_type) === i)
            .map((obs) => <p key={obs.observation_id}>
              {conditions[obs.property]} — أحدث قراءة مسجّلة، لم يُحكم عليها: {obs.value} {units[obs.unit ?? ''] ?? obs.unit ?? '(بلا وحدة)'}
              {' · وقت الرصد: '}{obs.observed_at ?? '—'}
            </p>)}
        </div>}
      </div>
      {seasonId && <SeedPlacementForm fieldId={fieldId} seasonId={seasonId} scope={scope} onRecorded={() => void readFieldContext()}
        recorded={(fieldContext?.field_context.observations ?? []).filter(isRecordedDepth)
          .map((obs) => ({ observation_id: obs.observation_id, value: obs.value as number, source_id: obs.source_id ?? '' }))} />}
      <button type="button" className="rounded border p-2 text-sm" disabled={busy}
        onClick={() => { setZoneId(''); setFrom(''); setTo(''); setRisk('unknown'); void screen([]); }}>
        {busy ? 'جارٍ التقييم…' : 'قراءة المناطق وإعادة التقييم من دون قياسات'}
      </button>
      {error && <p role="alert" className="text-sm text-amber-500">تعذّر التقييم الآمن؛ تحقّق من حدود المناطق والموسم أو أعد القراءة. لا توجد نتيجة معتمدة.</p>}
      {!!result?.zones_outside_season && <p role="status" className="text-xs">
        للحقل مناطق مرسومة لموسم آخر أو بلا موسم (العدد: {result.zones_outside_season})؛ لا تُستعمل هنا، وتمنع حفظ منطقة جديدة فوقها.
      </p>}
      {result?.reason && <p role="status">{reasons[result.reason] ?? result.reason}</p>}
      {renderMap && bounds?.isValid() && (
        <>
          <MapContainer key={revision} bounds={bounds} maxZoom={19} style={{ height: 230, background: '#e2e8f0' }} scrollWheelZoom={false}>
            <GeoJSON data={result} style={(feature) => ({
              color: feature?.properties.status === 'advisory_candidate' ? '#0369a1' : '#92400e',
              fillOpacity: 0.35, weight: 2,
            })} />
          </MapContainer>
          <p className="text-xs">أزرق: نطاق تقاطع يدوي استرشادي · بني: حجب/مرجع غير صالح للتنفيذ. لا خريطة أساس خارجية.</p>
          <ul className="space-y-2 text-xs">
            {result.features.map(({ properties: p }, i) => <li key={`${p.kind}-${p.zone_id ?? i}`} className="rounded border p-2">
              <strong>{p.zone_id ?? (p.kind === 'exclusion-zone' ? 'استبعاد' : 'مساحة غير معيّنة')}</strong>
              {' — '}{p.reason ? reasons[p.reason] ?? `سبب غير معروف (${p.reason})` : p.message_ar ?? p.status}
              {p.candidate_range_mm && <p>تقاطع استرشادي: {p.candidate_range_mm.min}–{p.candidate_range_mm.max} مم</p>}
              {p.reference_range_mm && <p>مرجع: {p.reference_range_mm.min}–{p.reference_range_mm.max} مم</p>}
              {p.source && <p>المصدر: {p.source}</p>}
              {p.source_scope && <p>{p.source_scope}</p>}
            </li>)}
          </ul>
        </>
      )}
      {!!zones.length && <div className="space-y-2 text-sm">
        <p>تقييم يدوي غير متحقق لمنطقة بعينها؛ لا يُستنتج من لون التربة أو صور الأقمار الصناعية.</p>
        <label className="block">المنطقة <select value={zoneId} className="rounded border p-1 text-slate-900"
          onChange={(e) => { setZoneId(e.target.value); setFrom(''); setTo(''); setRisk('unknown'); }}>
          <option value="">اختر منطقة</option>
          {zones.map(({ properties: p }) => <option key={p.zone_id} value={p.zone_id ?? ''}>{p.zone_id}</option>)}
        </select></label>
        <div className="flex flex-wrap gap-2">
          <label>بداية طبقة الرطوبة المناسبة (مم) <input aria-label="بداية طبقة الرطوبة المناسبة (مم)" type="number" min="0" max="1000" step="any" value={from} onChange={(e) => setFrom(e.target.value)} className="w-24 rounded border p-1 text-slate-900" /></label>
          <label>نهاية الطبقة (مم) <input aria-label="نهاية الطبقة (مم)" type="number" min="0" max="1000" step="any" value={to} onChange={(e) => setTo(e.target.value)} className="w-24 rounded border p-1 text-slate-900" /></label>
        </div>
        <label className="block">تقييم مهد البذرة (حرارة، ملوحة، قشرة، انضغاط) <select value={risk}
          className="rounded border p-1 text-slate-900" onChange={(e) => setRisk(e.target.value as Assessment['seedbed_risk'])}>
          <option value="unknown">غير مقيّم</option><option value="clear">مقيّم ولا مخاطر مرصودة</option><option value="adverse">مخاطر مرصودة</option>
        </select></label>
        <button type="button" disabled={busy || !valid} className="rounded border p-2 disabled:opacity-50" onClick={() => {
          if (!valid || !chosen || !chosen.zone_id || chosen.zone_version === null) return;
          void screen([...saved.filter((x) => x.zone_id !== zoneId), { zone_id: chosen.zone_id, zone_version: chosen.zone_version, moisture_from_mm: a, moisture_to_mm: b, seedbed_risk: risk }]);
        }}>حساب نطاق استرشادي غير محفوظ</button>
      </div>}
    </section>
  );
}
