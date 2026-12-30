import { CheckCircle2, FileDown, Gauge, Layers3, ShieldAlert, XCircle } from 'lucide-react';

export interface VraPrescriptionZone {
  zone_id?: string;
  productivity_class?: string;
  area_ha?: number;
  rate?: number;
  unit?: string;
  product_type?: string;
  confidence?: number;
  evidence_level?: string;
  rationale_ar?: string;
}

export interface VraLabResult {
  result_id?: string;
  analyte?: string;
  value?: number | string;
  unit?: string;
  method_code?: string;
  sampled_on?: string;
  zone_id?: string;
  reason?: string;
}

export interface VraPrescription {
  prescription_id?: string;
  product_type?: string;
  crop?: string;
  base_rate?: number;
  base_rate_basis?: { source?: string; calculated_from_laboratory?: boolean; statement_ar?: string };
  product_ref?: string | null;
  product_grade_pct?: number | null;
  nutrient?: string | null;
  laboratory_basis?: { statement_ar?: string; results?: VraLabResult[]; not_eligible?: VraLabResult[] };
  average_rate?: number | null;
  unit?: string;
  total_area_ha?: number;
  confidence?: number;
  readiness_status?: string;
  requires_agronomist_review?: boolean;
}

export interface VraPrescriptionPanelProps {
  prescription?: VraPrescription | null;
  zones: VraPrescriptionZone[];
  warnings?: string[];
  readinessStatus?: string;
  onApprove?: (prescription: VraPrescription | null, zones: VraPrescriptionZone[]) => void;
  onRefine?: () => void;
  onReject?: () => void;
}

const classLabel: Record<string, string> = {
  high: 'مرتفعة',
  medium: 'متوسطة',
  low: 'منخفضة',
};

const analyteLabel: Record<string, string> = {
  phosphorus_mg_kg: 'الفوسفور',
  ph: 'الحموضة (pH)',
};

const notEligibleLabel: Record<string, string> = {
  phosphorus_not_deficient: 'الفوسفور غير ناقص؛ لا يدعم الجرعة',
  ph_not_acid: 'التربة غير حامضية؛ لا يُضاف الجير',
  impossible_value: 'قيمة غير ممكنة فيزيائياً؛ راجع المختبر',
  declared_nutrient_is_not_p2o5: 'العنصر المعلن للجرعة ليس P2O5',
  overruled_by_conflicting_result: 'تعارضها نتيجة أخرى في المنطقة نفسها',
  product_is_not_phosphorus_only: 'السماد المسمّى يحمل عناصر غير الفوسفور',
  phosphorus_product_details_missing: 'بيانات السماد ناقصة (العنصر أو التركيبة أو النسبة)',
  phosphorus_product_grade_mismatch: 'النسبة المعلنة لا تطابق تركيبة السماد',
  invalid_lab_zone: 'منطقة العينة غير محددة',
  lab_results_incomplete: 'لم تصل كل نتائج الحقل؛ لا يُبنى على الباقي',
  unit_not_comparable: 'وحدة غير مطابقة',
  method_not_calibrated: 'طريقة غير معايرة لهذا الاستعمال',
  sample_depth_unknown: 'عمق العينة غير مُعلن',
  sample_collection_date_unknown: 'تاريخ العينة غير معروف',
  sample_dated_in_future: 'تاريخ العينة في المستقبل',
  sample_older_than_current_advice_policy: 'عينة قديمة',
};

/** Lab values worth showing beside the dose; results about another analyte are left out. */
function shownLabResults(prescription: VraPrescription): VraLabResult[] {
  const basis = prescription.laboratory_basis;
  return [
    ...(basis?.results ?? []),
    ...(basis?.not_eligible ?? []).filter((r) => r.reason !== 'analyte_not_relevant_to_product'),
  ];
}

export function VraPrescriptionPanel({
  prescription,
  zones,
  warnings = [],
  readinessStatus,
  onApprove,
  onRefine,
  onReject,
}: VraPrescriptionPanelProps) {
  if (!prescription || !zones.length) return null;
  const status = readinessStatus || prescription.readiness_status || 'proposal_only';
  const labResults = shownLabResults(prescription);
  const product = [
    prescription.product_ref,
    prescription.nutrient &&
      `${prescription.nutrient}${typeof prescription.product_grade_pct === 'number' ? ` ${prescription.product_grade_pct}٪` : ''}`,
  ].filter(Boolean).join(' · ');
  return (
    <div className="rounded-2xl border border-violet-100 bg-white/95 p-3 shadow-xs" data-testid="vra-prescription-panel">
      {(!onApprove || !onRefine || !onReject) && <p role="status" className="mb-2 text-xs text-amber-700">بعض الإجراءات غير متاحة في هذا العرض؛ لم يُحفظ المقترح أو يُعتمد.</p>}
      <div className="mb-2 flex items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-1 text-sm font-semibold text-slate-800">
            <Gauge className="h-4 w-4" /> وصفة VRA مقترحة
          </div>
          <div className="text-xs text-slate-500">Map-based · لا تُحفظ ولا تُصدّر للآلة إلا بعد الموافقة والمراجعة</div>
        </div>
        <span className="rounded-full border border-violet-100 bg-violet-50 px-2 py-1 text-xs text-violet-700">
          V62 VRA
        </span>
      </div>

      <div className="mb-2 grid grid-cols-2 gap-2 text-xs text-slate-600 sm:grid-cols-5">
        <div className="rounded-xl bg-slate-50 p-2"><Layers3 className="mb-1 h-3 w-3" /> المناطق: {zones.length}</div>
        <div className="rounded-xl bg-slate-50 p-2" data-testid="vra-product">المنتج: {prescription.product_type ?? 'fertilizer'}{product && ` · ${product}`}</div>
        <div className="rounded-xl bg-slate-50 p-2" data-testid="vra-base-rate">المعدل الأساسي: {prescription.base_rate ?? '—'} {prescription.unit ?? ''}</div>
        <div className="rounded-xl bg-slate-50 p-2">المتوسط: {prescription.average_rate ?? '—'} {prescription.unit ?? ''}</div>
        <div className="rounded-xl bg-slate-50 p-2">الثقة: {typeof prescription.confidence === 'number' ? `${Math.round(prescription.confidence * 100)}٪` : '—'}</div>
      </div>

      <div className="mb-2 rounded-xl border border-slate-100 p-2 text-[11px] text-slate-600" data-testid="vra-rate-origin">
        {prescription.base_rate_basis?.statement_ar && <p>{prescription.base_rate_basis.statement_ar}</p>}
        {labResults.length === 0 && <p>لا نتيجة مختبر تخصّ هذا المنتج.</p>}
        {labResults.map((r, i) => (
          <p key={`${r.result_id ?? ''}-${i}`} data-testid="vra-lab-result">
            نتيجة المختبر: {analyteLabel[r.analyte ?? ''] ?? r.analyte ?? '—'} {r.value ?? '—'} {r.unit && r.unit !== '1' ? r.unit : ''}
            {' · '}الطريقة: {r.method_code ?? 'غير معلنة'} · تاريخ العينة: {r.sampled_on ?? 'غير معروف'}
            {r.zone_id ? ` · المنطقة: ${r.zone_id}` : ''}
            {r.reason ? ` — ${notEligibleLabel[r.reason] ?? r.reason}` : ''}
          </p>
        ))}
      </div>

      {warnings.length > 0 && (
        <div className="mb-2 rounded-xl border border-amber-100 bg-amber-50 p-2 text-[11px] text-amber-700" data-testid="vra-warning-box">
          <div className="mb-1 flex items-center gap-1 font-semibold"><ShieldAlert className="h-3 w-3" /> تنبيهات قبل الاعتماد</div>
          <ul className="list-disc space-y-1 pr-4">
            {warnings.map((w, i) => <li key={`${w}-${i}`}>{w}</li>)}
          </ul>
        </div>
      )}

      <div className="space-y-2">
        {zones.slice(0, 8).map((z, i) => (
          <div key={z.zone_id ?? i} className="rounded-xl border border-slate-100 bg-slate-50 p-2" data-testid="vra-zone-card">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
              <span>المنطقة: {z.zone_id ?? `zone-${i + 1}`}</span>
              <span>الإنتاجية: {classLabel[z.productivity_class ?? ''] ?? z.productivity_class ?? '—'}</span>
              {typeof z.rate === 'number' && <span data-testid="vra-rate">المعدل: {z.rate} {z.unit ?? prescription.unit ?? ''}</span>}
              {typeof z.area_ha === 'number' && <span>{z.area_ha.toFixed(2)} هـ</span>}
            </div>
            {z.rationale_ar && <div className="mt-1 text-[11px] text-slate-500">{z.rationale_ar}</div>}
            {z.evidence_level && <div className="mt-1 text-[11px] text-slate-400">الدليل: {z.evidence_level}</div>}
          </div>
        ))}
      </div>

      <div className="mt-2 text-[11px] text-slate-400" data-testid="vra-readiness-status">الحالة: {status}</div>
      <div className="mt-3 flex flex-wrap gap-1">
        {onApprove && (
          <button type="button" data-testid="vra-approve" onClick={() => onApprove?.(prescription, zones)} className="inline-flex items-center gap-1 rounded-lg border border-emerald-200 bg-white px-2 py-1 text-xs text-emerald-700 hover:bg-emerald-50">
            <CheckCircle2 className="h-3 w-3" /> مراجعة الوصفات المحفوظة
          </button>
        )}
        <button type="button" data-testid="vra-export-disabled" disabled className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 text-xs text-slate-400">
          <FileDown className="h-3 w-3" /> تصدير آلة بعد الموافقة فقط
        </button>
        {onRefine && (
          <button type="button" data-testid="vra-refine" onClick={onRefine} className="inline-flex items-center gap-1 rounded-lg border border-violet-200 bg-white px-2 py-1 text-xs text-violet-700 hover:bg-violet-50">
            فتح تحاليل الحقل
          </button>
        )}
        {onReject && (
          <button type="button" data-testid="vra-reject" onClick={onReject} className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-xs text-slate-500 hover:bg-slate-100">
            <XCircle className="h-3 w-3" /> إخفاء محلي
          </button>
        )}
      </div>
    </div>
  );
}
