import { farmSelectorLabels as labels, type FarmCheck, type FarmChecksSnapshot } from '../lib/farmSettings';

const titles = {
  sensor_difference: 'فرق رطوبة التربة',
  irrigation_min_efficiency_pct: 'كفاءة الري',
  ndvi_change: 'تغيّر الغطاء النباتي',
  advice_max_age_hours: 'أقصى عمر للمشورة',
};

function details(key: string, row?: FarmCheck) {
  if (!row) return 'الفحص غير متاح';
  if (row.status === 'unset') return 'غير محدد';
  const unit = typeof row.unit === 'string' ? row.unit : '';
  const selector = typeof row.selector === 'string' && Object.prototype.hasOwnProperty.call(labels, row.selector) ? labels[row.selector] : '';
  if (row.status === 'not_configured_for_method') return 'الحد غير محدد لطريقة ' + selector;
  if (row.status === 'alert' || row.status === 'within_limit') {
    const n = row.difference ?? row.measured_pct ?? row.delta;
    if (!Number.isFinite(n) || !Number.isFinite(row.threshold)) return 'بيانات القياس غير مكتملة';
    return <>
      {row.status === 'alert' ? 'تنبيه' : 'ضمن الحد'} · {key === 'irrigation_min_efficiency_pct' && selector + ' · '}
      القياس <bdi>{n}</bdi> {unit} · {key === 'irrigation_min_efficiency_pct' ? 'الحد الأدنى' : 'الحد'} {row.threshold} {unit}
    </>;
  }
  const limits = Object.entries(row.value ?? {}).filter(([k, v]) => Object.prototype.hasOwnProperty.call(labels, k) && Number.isFinite(v))
    .map(([k, v]) => labels[k] + ' ' + v + ' ' + unit).join('، ');
  if (key === 'advice_max_age_hours' && row.status === 'configured' && limits) {
    return <>إعداد فقط · {limits}. تفعيل فحص العمر مستقل.</>;
  }
  return <>القياس غير متاح{limits && ' · الإعدادات المسجّلة · ' + limits}</>;
}

// Render the snapshot returned with this recommendation. Current settings may have changed.
export default function FarmChecks({ snapshot, fieldId }: { snapshot?: FarmChecksSnapshot; fieldId: string }) {
  if (!snapshot) return null;
  const rows = snapshot.field_id === fieldId && ['assessed', 'unset'].includes(snapshot.status)
    ? snapshot.checks : undefined;
  return <section aria-label="فحوص المزرعة" className="space-y-2 rounded-xl border border-sahool-border p-3 text-xs text-sahool-text">
    <h4 className="font-bold">فحوص المزرعة وقت التوصية
      {snapshot.requires_review && <span className="text-ops-danger"> · تحتاج إلى مراجعة</span>}
    </h4>
    {!rows ? <p>{snapshot.status === 'restricted' ? 'عرض الفحوص مقيّد بالصلاحيات.'
      : snapshot.status === 'unbound' ? 'تعذّر تحديد مزرعة الحقل.' : 'فحوص المزرعة غير متاحة.'}</p>
      : <dl className="grid gap-3 sm:grid-cols-2">
        {Object.entries(titles).map(([key, title]) => {
          const row = rows[key];
          return <div key={key}>
            <dt className="font-semibold">{title}
              {Number.isSafeInteger(row?.version) && <span className="font-normal text-sahool-muted"> · الإصدار {row.version}</span>}
            </dt>
            <dd className={row?.status === 'alert' ? 'text-ops-danger' : ''}>{details(key, row)}</dd>
          </div>;
        })}
      </dl>}
  </section>;
}
