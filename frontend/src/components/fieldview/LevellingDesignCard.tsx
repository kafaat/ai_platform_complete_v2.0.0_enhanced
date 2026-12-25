import { useEffect, useRef, useState, type FormEvent } from 'react';
import { getAuthScope } from '../../lib/authStorage';
import { kongApi } from '../../services/api/client';

type Props = { fieldId: string; authScope: string };
type Preview = {
  schema: string;
  field_id: string;
  geometry_version: number;
  boundary_source: string;
  local_compliance_evaluated: boolean;
  survey_ref: string;
  input_basis: string;
  design_digest: string;
  review_only: boolean;
  execution_authorized: boolean;
  survey_accuracy_verified: boolean;
  status: 'complete' | 'partial_coverage';
  design: {
    status: string;
    cut: { volume_m3: number };
    fill: { volume_m3: number };
    coverage: { measured_area_m2: number; unmeasured_area_m2: number };
    topsoil?: { strip_volume_m3: number };
    rtk_grid_provenance: {
      points_used: number; excluded_outlier_ids: string[]; farthest_cell_from_point_m: number;
    };
  };
};

const numericFields = [
  ['reference_x', 'شرق النقطة المرجعية (م)'],
  ['reference_y', 'شمال النقطة المرجعية (م)'],
  ['reference_elevation_m', 'المنسوب المستهدف عند النقطة (م)'],
  ['main_axis_azimuth_deg', 'اتجاه المحور من الشمال مع عقارب الساعة (°)'],
  ['main_slope_pct', 'الميل الطولي (%)'],
  ['cross_slope_pct', 'الميل العرضي (%)'],
  ['cell_size_m', 'ضلع الخلية (م)'],
  ['search_radius_m', 'نصف قطر البحث (م)'],
  ['min_points_per_cell', 'أقل عدد نقاط للخلية'],
] as const;
const inputClass = 'mt-1 w-full rounded-lg border border-slate-600 bg-slate-900 p-2 text-sm text-slate-100';
const format = (n: number) => n.toLocaleString('en-US', { maximumFractionDigits: 3 });

function matches(result: Preview, fieldId: string, surveyRef: string, strip: boolean) {
  const d = result?.design;
  const coverage = d?.coverage;
  const points = d?.rtk_grid_provenance;
  const valid = (n: number) => Number.isFinite(n) && n >= 0;
  return result?.schema === 'field_levelling.v1' && result.field_id === fieldId &&
    result.boundary_source === 'fields.geometry' && result.local_compliance_evaluated === false &&
    result.survey_ref === surveyRef && result.input_basis === 'caller_supplied' &&
    result.review_only === true && result.execution_authorized === false &&
    result.survey_accuracy_verified === false && Number.isInteger(result.geometry_version) &&
    result.geometry_version > 0 && /^[a-f0-9]{64}$/.test(result.design_digest) &&
    valid(d?.cut?.volume_m3) && valid(d?.fill?.volume_m3) &&
    valid(coverage?.measured_area_m2) && coverage.measured_area_m2 > 0 &&
    valid(coverage?.unmeasured_area_m2) &&
    Number.isInteger(points?.points_used) && points.points_used > 0 &&
    Array.isArray(points.excluded_outlier_ids) && valid(points.farthest_cell_from_point_m) &&
    (strip ? valid(d.topsoil?.strip_volume_m3 ?? NaN) : d.topsoil == null) &&
    d.status === result.status && (coverage.unmeasured_area_m2 > 0
      ? result.status === 'partial_coverage' : result.status === 'complete');
}

/** RTK preview only. MapHub remounts on session, field or geometry change. */
export default function LevellingDesignCard({ fieldId, authScope }: Props) {
  const [result, setResult] = useState<Preview | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [strip, setStrip] = useState(false);
  const revision = useRef(0);
  useEffect(() => () => { revision.current += 1; }, []);
  function clearPreview() {
    revision.current += 1;
    setResult(null);
    setError('');
    setBusy(false);
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    clearPreview();
    const id = revision.current;
    const current = () => id === revision.current && !!authScope && getAuthScope() === authScope;
    if (!current()) return;
    const form = event.currentTarget;
    const file = (form.elements.namedItem('survey') as HTMLInputElement).files?.[0];
    const data = new FormData(form);
    const value = (key: string) => String(data.get(key) ?? '').trim();
    if (!file?.size || file.size > 500000) {
      setError('اختر ملف مسح CSV لا يتجاوز 500 ألف بايت.');
      return;
    }
    if (numericFields.some(([key]) => !value(key) || !Number.isFinite(Number(value(key))))) {
      setError('أكمل قيم المستوى والشبكة.');
      return;
    }
    const { cell_size_m, search_radius_m, min_points_per_cell, ...plane } =
      Object.fromEntries(numericFields.map(([key]) => [key, Number(value(key))]));
    setBusy(true);
    try {
      const survey_csv = await file.text();
      if (!current()) return;
      const { data: preview } = await kongApi.post<Preview>('/api/v1/economics/feasibility', {
        levelling_design: {
          field_id: fieldId, input_basis: 'caller_supplied', survey_ref: file.name, survey_csv,
          plane: { ...plane, crs: value('crs'), vertical_datum: value('vertical_datum') },
          cell_size_m, search_radius_m, min_points_per_cell,
          exclude_flagged_outliers: value('outliers') === 'exclude',
          ...(strip && {
            topsoil_strip_depth_m: Number(value('depth')), topsoil_scope: value('scope'),
          }),
        },
      }, { expectedAuthScope: authScope });
      if (!current()) return;
      if (!matches(preview, fieldId, file.name, strip)) {
        setError('تعذّر التحقق من نتيجة التصميم لهذا الحقل.');
        return;
      }
      setResult(preview);
    } catch (reason) {
      if (!current()) return;
      const status = (reason as { response?: { status?: number } })?.response?.status;
      setError(status === 403 || status === 404 ? 'الحقل غير متاح أو لا تملك صلاحية التخطيط.'
        : status === 422 ? 'راجع حدود الحقل ونطاق UTM ومرجع المناسيب ونقاط المسح وإعدادات الشبكة.'
        : 'تعذّر تحميل التصميم. أعد المحاولة عند توفر الخدمة.');
    } finally {
      if (current()) setBusy(false);
    }
  }

  return (
    <details className="mb-3 rounded-2xl border border-slate-700 bg-slate-950/40 p-3 text-xs text-slate-200">
      <summary className="cursor-pointer text-sm font-bold">تصميم تسوية الأرض</summary>
      <p className="my-2">معاينة لحدود الحقل المحفوظة من مسح RTK ثابت بالمتر. لا تعتمد دقة المسح ولا تأذن بالتنفيذ.</p>
      <form onSubmit={submit} onChange={clearPreview} className="space-y-3">
        <label className="block">ملف نقاط المسح (CSV)
          <input aria-required="true" name="survey" type="file" accept=".csv,text/csv" className={inputClass} />
        </label>
        <details>
          <summary className="cursor-pointer">أعمدة الملف وإشارة الميل</summary>
          <code dir="ltr" className="block break-all">point_id,x,y,z,crs,fix_type,horizontal_accuracy_m,vertical_accuracy_m,observed_at,antenna_height_m,base_station_id,vertical_datum</code>
          <p>يعبّر z عن منسوب الأرض. استخدم rtk_fixed ونطاق الحقل نفسه. الميل الموجب صعود على المحور أو باتجاه يمينه.</p>
        </details>
        <div className="grid grid-cols-2 gap-2">
          <label>نطاق WGS84 UTM
            <input required name="crs" dir="ltr" placeholder="EPSG:32638" className={inputClass} />
          </label>
          <label>مرجع المناسيب
            <input required name="vertical_datum" dir="ltr" className={inputClass} />
          </label>
          {numericFields.map(([key, title]) => (
            <label key={key}>{title}
              <input required name={key} type="number" step={key === 'min_points_per_cell' ? 1 : 'any'} className={inputClass} />
            </label>
          ))}
          <label>النقاط الشاذة
            <select name="outliers" required className={inputClass} defaultValue="">
              <option value="" disabled>اختر المعالجة</option>
              <option value="exclude">استبعاد</option><option value="keep">إبقاء</option>
            </select>
          </label>
        </div>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={strip} onChange={e => setStrip(e.target.checked)} />
          تقدير كشط التربة السطحية وإعادتها
        </label>
        {strip && <div className="grid grid-cols-2 gap-2">
          <label>عمق الكشط (م)<input name="depth" type="number" step="any" required className={inputClass} /></label>
          <label>نطاق الكشط<select name="scope" required defaultValue="" className={inputClass}>
            <option value="" disabled>اختر النطاق</option>
            <option value="worked_cells">مواضع الحفر والردم</option>
            <option value="measured_boundary">المساحة المحسوبة كلها</option>
          </select></label>
        </div>}
        <button type="submit" disabled={busy} className="rounded-lg bg-emerald-700 px-3 py-2 font-semibold text-white disabled:opacity-60">
          {busy ? 'جارٍ حساب الكميات…' : 'معاينة الحفر والردم'}
        </button>
      </form>
      {error && <p role="alert" className="mt-2 text-amber-300">{error}</p>}
      {result && getAuthScope() === authScope && <div role="status" className="mt-3 space-y-1">
        {result.status === 'partial_coverage' && <p className="text-amber-300">
          تغطية جزئية. الكميات للمساحة المحسوبة فقط. لا نقاط كافية لحساب {format(result.design.coverage.unmeasured_area_m2)} م².
        </p>}
        <p>المساحة المحسوبة {format(result.design.coverage.measured_area_m2)} م² · إصدار الحدود {result.geometry_version}</p>
        <p className="text-amber-300">
          المناسيب بين النقاط مقدَّرة لا مقيسة. النقاط المستخدمة {format(result.design.rtk_grid_provenance.points_used)}
          {result.design.rtk_grid_provenance.excluded_outlier_ids.length > 0 &&
            <> والمستبعدة {format(result.design.rtk_grid_provenance.excluded_outlier_ids.length)}</>}.
          أبعد خلية عن أقرب نقطة مسح {format(result.design.rtk_grid_provenance.farthest_cell_from_point_m)} م.
        </p>
        <p>الحفر {format(result.design.cut.volume_m3)} م³ · الردم {format(result.design.fill.volume_m3)} م³</p>
        {result.design.topsoil && <p>الكشط والإعادة لكل منهما {format(result.design.topsoil.strip_volume_m3)} م³</p>}
        <p className="break-all">بصمة التصميم <bdi>{result.design_digest}</bdi></p>
      </div>}
    </details>
  );
}
