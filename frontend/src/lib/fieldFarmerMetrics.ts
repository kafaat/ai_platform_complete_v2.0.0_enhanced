import type { CurrentNdviSignal, NdviProvenance } from './fieldSignals';

// FieldView 4-Metric Farmer View — مستوحى من Kisan360/Farmonaut: يبسّط حالة الحقل
// إلى أربعة مؤشّرات يفهمها الفلاح فوراً — خضرة الغطاء · الماء/الرطوبة · التغذية/النيتروجين
// · خطر الطقس — بدل عرض كلّ المؤشّرات الخام. التفاصيل تبقى اختياريّة في الشاشات الأخرى.
//
// صدق المصدر: كلّ مؤشّر مشتقّ من قيمة حقيقيّة (NDVI الحيّ · رطوبة تربة جهاز · توصية
// نيتروجين التربة · تنبّؤ الطقس). عند غياب الإشارة تُعرَض الحالة 'unknown' صراحةً بدل
// رقم ملفَّق. العتبات موثّقة أدناه وقابلة للمراجعة الزراعيّة.
export type FarmerMetricStatus = 'good' | 'watch' | 'risk' | 'unknown';
export type FarmerMetricKey = 'health' | 'water' | 'nutrition' | 'weather';

export interface FarmerMetric {
  key: FarmerMetricKey;
  label: string;
  status: FarmerMetricStatus;
  value: string;
  reason: string;
  provenance?: string;
}

export interface FarmerMetricsInput {
  /** NDVI الحيّ (0..1). */
  ndvi?: number | null;
  ndviObservation?: CurrentNdviSignal | null;
  ndviProvenance?: NdviProvenance | null;
  /** رطوبة التربة % من أحدث قراءة جهاز. */
  soilMoisturePct?: number | null;
  /** حالة النيتروجين من توصية التربة. */
  nitrogenStatus?: 'adequate' | 'deficit' | 'excess' | null;
  /** إشارات الطقس القادم (قِيَم فعليّة من التنبّؤ). */
  weather?: { tempMaxC?: number | null; windMs?: number | null; rainMm?: number | null } | null;
}

const STATUS_ORDER: Record<FarmerMetricStatus, number> = { risk: 0, watch: 1, unknown: 2, good: 3 };

// AG-05 (تدقيق المصطلحات 2026-12-04): NDVI وحده يقيس خضرة الغطاء لا صحّة النبات — والمنتج
// نفسه يُعلن semantics=canopy_greenness وagronomic_health_assessed=false. التسمية والأسباب
// تتبع ذلك؛ العتبات والحالات باقية كما هي (مراجعتها قرار زراعيّ منفصل).
const GREENNESS_LABEL = 'خضرة الغطاء (NDVI)';

function ndviProvenanceLabel(p?: NdviProvenance | null): string {
  const unknown = 'غير متاح';
  return [
    `المصدر: ${p?.source ?? unknown}`,
    `تاريخ الرصد: ${p?.acquiredAt ?? unknown}`,
    `درجة الجودة: ${p?.qualityScore ?? unknown}`,
    `البكسلات الصالحة: ${p?.validPixelPct == null ? unknown : p.validPixelPct + '%'}`,
  ].join(' · ');
}

function healthMetric(ndvi?: number | null, metadata?: NdviProvenance | null): FarmerMetric {
  if (ndvi == null || !Number.isFinite(ndvi)) {
    return { key: 'health', label: GREENNESS_LABEL, status: 'unknown', value: '—', reason: 'لا يوجد NDVI حيّ للحقل بعد.' };
  }
  const provenance = ndviProvenanceLabel(metadata);
  const v = `NDVI ${ndvi.toFixed(2)}`;
  if (ndvi >= 0.6) return { key: 'health', label: GREENNESS_LABEL, status: 'good', value: v, provenance, reason: 'غطاء أخضر كثيف — NDVI وحده لا يشخّص الصحّة.' };
  if (ndvi >= 0.35) return { key: 'health', label: GREENNESS_LABEL, status: 'watch', value: v, provenance, reason: 'غطاء أخضر متوسّط — NDVI وحده لا يشخّص الصحّة؛ راقب الحقل.' };
  return { key: 'health', label: GREENNESS_LABEL, status: 'risk', value: v, provenance, reason: 'غطاء أخضر ضعيف — قد يعني طوراً مبكّراً أو إجهاداً؛ يلزم فحص ميدانيّ.' };
}

function waterMetric(pct?: number | null): FarmerMetric {
  if (pct == null || !Number.isFinite(pct)) {
    return { key: 'water', label: 'الماء/الرطوبة', status: 'unknown', value: '—', reason: 'لا قراءة رطوبة تربة من الأجهزة.' };
  }
  const v = `رطوبة ${Math.round(pct)}%`;
  if (pct >= 35) return { key: 'water', label: 'الماء/الرطوبة', status: 'good', value: v, reason: 'رطوبة كافية.' };
  if (pct >= 20) return { key: 'water', label: 'الماء/الرطوبة', status: 'watch', value: v, reason: 'رطوبة متوسّطة — قد يلزم ريّ قريباً.' };
  return { key: 'water', label: 'الماء/الرطوبة', status: 'risk', value: v, reason: 'رطوبة منخفضة — الريّ مطلوب.' };
}

function nutritionMetric(status?: 'adequate' | 'deficit' | 'excess' | null): FarmerMetric {
  if (status == null) {
    return { key: 'nutrition', label: 'التغذية/النيتروجين', status: 'unknown', value: '—', reason: 'تتطلّب تحليل تربة/توصية نيتروجين.' };
  }
  if (status === 'adequate') return { key: 'nutrition', label: 'التغذية/النيتروجين', status: 'good', value: 'كافٍ', reason: 'النيتروجين ضمن النطاق.' };
  if (status === 'excess') return { key: 'nutrition', label: 'التغذية/النيتروجين', status: 'watch', value: 'زائد', reason: 'نيتروجين زائد — قلّل التسميد.' };
  return { key: 'nutrition', label: 'التغذية/النيتروجين', status: 'risk', value: 'نقص', reason: 'نقص نيتروجين — يلزم تسميد.' };
}

function weatherMetric(w?: FarmerMetricsInput['weather']): FarmerMetric {
  if (!w || (w.tempMaxC == null && w.windMs == null && w.rainMm == null)) {
    return { key: 'weather', label: 'خطر الطقس', status: 'unknown', value: '—', reason: 'لا تنبّؤ طقس متاح.' };
  }
  const risks: string[] = [];
  if (w.tempMaxC != null && w.tempMaxC >= 42) risks.push(`حرارة ${Math.round(w.tempMaxC)}°`);
  if (w.windMs != null && w.windMs >= 10) risks.push(`رياح ${Math.round(w.windMs)}م/ث`);
  if (w.rainMm != null && w.rainMm >= 10) risks.push(`مطر ${Math.round(w.rainMm)}مم`);
  if (risks.length >= 2) return { key: 'weather', label: 'خطر الطقس', status: 'risk', value: risks.join(' · '), reason: 'ظروف خطرة — أجّل الرشّ/الريّ.' };
  if (risks.length === 1) return { key: 'weather', label: 'خطر الطقس', status: 'watch', value: risks[0], reason: 'انتباه لظرف طقس واحد.' };
  return { key: 'weather', label: 'خطر الطقس', status: 'good', value: 'مستقرّ', reason: 'لا مخاطر طقس قريبة.' };
}

export function buildFarmerMetrics(input: FarmerMetricsInput): FarmerMetric[] {
  return [
    input.ndviObservation
      ? healthMetric(input.ndviObservation.value, {
          source: input.ndviObservation.source,
          acquiredAt: input.ndviObservation.acquisitionDate,
          qualityScore: input.ndviObservation.qualityScore,
          validPixelPct: input.ndviObservation.validPixelPct,
        })
      : healthMetric(input.ndvi, input.ndviProvenance),
    waterMetric(input.soilMoisturePct),
    nutritionMetric(input.nitrogenStatus),
    weatherMetric(input.weather),
  ];
}

/** أسوأ حالة عبر المؤشّرات الأربعة (للترويسة/الفرز). */
export function worstFarmerStatus(metrics: FarmerMetric[]): FarmerMetricStatus {
  return metrics.reduce<FarmerMetricStatus>(
    (worst, m) => (STATUS_ORDER[m.status] < STATUS_ORDER[worst] ? m.status : worst),
    'good',
  );
}
