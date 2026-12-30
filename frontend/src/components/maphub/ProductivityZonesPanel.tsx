import { Beaker, CheckCircle2, Layers3, XCircle } from 'lucide-react';

export interface ProductivityZoneProposal {
  zone_id?: string;
  productivity_class?: 'high' | 'medium' | 'low' | string;
  label_ar?: string;
  score?: number;
  confidence?: number;
  area_ha?: number;
  drivers?: string[];
  recommended_use?: string;
}

export interface ProductivityZonesPanelProps {
  zones: ProductivityZoneProposal[];
  basis?: string;
  method?: string;
  status?: string;
  reasonCodes?: string[];
  /** Share of the field the zones cover, 0..1; absent when the answer does not state it. */
  classifiedShare?: number | null;
  limitations?: string[];
  onAccept?: (zones: ProductivityZoneProposal[]) => void;
  onReject?: () => void;
  onPlanSoilSampling?: (zones: ProductivityZoneProposal[]) => void;
}

const classLabel: Record<string, string> = {
  high: 'مرتفعة',
  medium: 'متوسطة',
  low: 'منخفضة',
};

const SHOWN = 5;

const limitationAr: Record<string, string> = {
  part_of_the_field_not_classified: 'جزء من الحقل لم يُصنَّف: لا بيانات فيه.',
  share_of_the_field_not_measured: 'لم تُقَس نسبة ما صُنّف من الحقل: حدوده لم تصل مع الطلب.',
  zones_not_smoothed: 'المناطق كما خرجت بلا تنعيم، وقد تكون متفرقة.',
  some_layers_left_out: 'استُبعدت طبقات لأنها لا تغطي ما يكفي من الحقل أو من أحد أجزائه، أو لا تميّز بينها.',
  smoothing_merged_some_low_cells: 'دمج التنعيم خلايا ضعيفة متفرقة في مناطق مجاورة؛ لا يعني غيابها أن الموضع سليم.',
  fewer_zones_than_requested: 'المناطق أقل من المطلوب: لا يميّز NDVI بينها أكثر.',
  caller_grid_georeferencing_required: 'موضع الشبكة مُعلَن من الطلب ولم يُتحقق منه.',
};

const reasonAr: Record<string, string> = {
  too_little_of_the_field_classified: 'صُنّف أقل من 60٪ من مساحة الحقل، فلا تُعرض مناطق.',
  zoning_basis_not_supported: 'لا تُقسَّم المناطق إلا من مؤشرات الصور؛ لا من التربة أو الطقس أو الغلة.',
};

export function ProductivityZonesPanel({
  zones,
  basis = 'multi_index',
  method,
  status,
  reasonCodes = [],
  classifiedShare,
  limitations = [],
  onAccept,
  onReject,
  onPlanSoilSampling,
}: ProductivityZonesPanelProps) {
  if (!zones.length) {
    if (status !== 'insufficient_data') return null;
    return <div role="status" data-testid="productivity-zones-insufficient" className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
      {reasonCodes.map(code => reasonAr[code]).find(Boolean)
        ?? 'لا توجد بيانات مؤشرات كافية لتحديد مناطق الإنتاجية. أضف صورة صالحة للحقل ثم أعد التحليل.'}
      {reasonCodes.length > 0 && <span className="sr-only">{reasonCodes.join(', ')}</span>}
    </div>;
  }
  return (
    <div className="rounded-2xl border border-amber-100 bg-white/95 p-3 shadow-xs" data-testid="productivity-zones-panel">
      {(!onAccept || !onPlanSoilSampling || !onReject) && <p role="status" className="mb-2 text-xs text-amber-700">بعض الإجراءات غير متاحة في هذا العرض؛ لم يُحفظ المقترح أو يُعتمد.</p>}
      <div className="mb-2 flex items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-1 text-sm font-semibold text-slate-800">
            <Layers3 className="h-4 w-4" /> مناطق إنتاجية مقترحة
          </div>
          <div className="text-xs text-slate-500">الأساس: {basis} · الطريقة: {method ?? "غير محددة"} · لا تُحفَظ إلا بعد التأكيد</div>
        </div>
        <span className="rounded-full border border-amber-100 bg-amber-50 px-2 py-1 text-xs text-amber-700">
          V60 zones
        </span>
      </div>
      <p className="mb-2 text-xs text-slate-500">المناطق مستمدة من المؤشرات المتاحة؛ لا تمثل غلة مقيسة أو احتمال صحة معايراً.</p>
      {typeof classifiedShare === 'number' && <p className="mb-1 text-xs text-slate-600" data-testid="productivity-zones-share">صُنّف {Math.floor(classifiedShare * 100)}٪ من مساحة الحقل.</p>}
      {limitations.filter(code => limitationAr[code]).map(code => <p key={code} className="mb-1 text-xs text-amber-700">{limitationAr[code]}</p>)}
      <div className="space-y-2">
        {zones.slice(0, SHOWN).map((z, i) => (
          <div key={z.zone_id ?? i} className="rounded-xl border border-slate-100 bg-slate-50 p-2" data-testid="productivity-zone-card">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
              <span data-testid="productivity-zone-class">الإنتاجية: {z.label_ar ?? classLabel[z.productivity_class ?? ''] ?? z.productivity_class}</span>
              {typeof z.score === 'number' && <span>الدرجة: {Math.round(z.score * 100)}٪</span>}
              {typeof z.confidence === 'number' && <span>درجة دعم استرشادية: {Math.round(z.confidence * 100)}٪</span>}
              {typeof z.area_ha === 'number' && <span>المساحة: {z.area_ha.toFixed(2)} هـ</span>}
            </div>
            {!!z.drivers?.length && <div className="mt-1 text-[11px] text-slate-400">الدوافع: {z.drivers.slice(0, 4).join(' · ')}</div>}
          </div>
        ))}
        {zones.length > SHOWN && <p className="text-xs text-slate-500">ومناطق أخرى غير معروضة هنا: {zones.length - SHOWN}</p>}
      </div>
      {(onAccept || onPlanSoilSampling || onReject) && (
        <div className="mt-3 flex flex-wrap gap-1">
          {onAccept && (
            <button type="button" data-testid="productivity-zones-accept" onClick={() => onAccept?.(zones)} className="inline-flex items-center gap-1 rounded-lg border border-emerald-200 bg-white px-2 py-1 text-xs text-emerald-700 hover:bg-emerald-50">
              <CheckCircle2 className="h-3 w-3" /> تنزيل مسوّدة المناطق
            </button>
          )}
          {onPlanSoilSampling && (
            <button type="button" data-testid="productivity-zones-soil-sampling" onClick={() => onPlanSoilSampling?.(zones)} className="inline-flex items-center gap-1 rounded-lg border border-sky-200 bg-white px-2 py-1 text-xs text-sky-700 hover:bg-sky-50">
              <Beaker className="h-3 w-3" /> خطط عينات التربة
            </button>
          )}
          {onReject && (
            <button type="button" data-testid="productivity-zones-reject" onClick={onReject} className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-xs text-slate-500 hover:bg-slate-100">
              <XCircle className="h-3 w-3" /> إخفاء محلي
            </button>
          )}
        </div>
      )}
    </div>
  );
}
