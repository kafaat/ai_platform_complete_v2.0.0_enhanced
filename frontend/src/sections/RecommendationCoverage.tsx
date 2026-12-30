import type { EngineResult } from '../services/api/fieldRecommendation';

const names: Record<string, string> = {
  irrigation: 'الريّ', fertilizer: 'التسميد', disease: 'الأمراض', yield: 'الحصاد',
  salinity_caution: 'تنبيه الملوحة',
};
const needs: Record<string, string> = {
  crop: 'المحصول', stage: 'مرحلة النمو', sowing_date: 'تاريخ البذر', et0_mm: 'البخر والنتح المرجعي',
  rain_recent_mm: 'المطر الأخير', forecast_rain_mm: 'المطر المتوقع', rain_mm_3d: 'مطر ثلاثة أيام',
  temp_c: 'الحرارة', humidity_pct: 'الرطوبة', salinity_class: 'تصنيف الملوحة', critical_ece: 'قياس الملوحة',
};

const statusText: Partial<Record<EngineResult['status'], string>> = {
  missing_data: 'تنقص بيانات', failed: 'تعذّر الحساب', unavailable: 'تعذّر الوصول إلى مصدر البيانات',
  disabled: 'معطّل في الإعدادات', not_applicable: 'لا ينطبق على هذا الحقل',
  no_action: 'اكتمل التقييم دون توصية', blocked: 'محجوب بقرار التحقق',
};

export function RecommendationCoverage({ results }: { results?: EngineResult[] }) {
  if (!Array.isArray(results)) return null;
  const notes = results.filter(r => r && r.status !== 'ready');
  if (!notes.length) return null;
  return (
    <ul aria-label="حالة محرّكات التوصية" className="space-y-1 px-3 py-2 rounded-lg bg-[#2a2310] text-sm text-amber-200">
      {notes.map(r => {
        const missing = Array.isArray(r.missing) ? r.missing.map(k => needs[k]).filter(Boolean) : [];
        return (
          <li key={r.id}>
            <strong>{names[r.id] ?? 'محرّك التوصية'}</strong>
            {' — '}{statusText[r.status] ?? 'حالة غير معروفة'}
            {missing.length > 0 && <> ({missing.join('، ')})</>}
          </li>
        );
      })}
    </ul>
  );
}
