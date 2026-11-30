import { useQuery } from '@tanstack/react-query';
import { useAuthStore } from '../../hooks/useAuth';
import { getAuthScope } from '../../lib/authStorage';
import { soilApi } from '../../services/api/client';
import { T } from '../ds';

type RecordValue = Record<string, unknown>;
const record = (value: unknown): RecordValue =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as RecordValue : {};
const text = (value: unknown): string => typeof value === 'string' && value.trim() ? value : 'غير متاح';
const strings = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];

export function scopedP3Evidence(value: unknown, tenant: string, field: string): RecordValue | null {
  const data = record(value);
  return data.tenant_id === tenant && data.field_id === field &&
    typeof data.product_id === 'string' && data.product_id.length > 0 ? data : null;
}

// A literature comparison is not a local approval or work authorization.
export function scopedReferenceProfile(value: unknown, tenant: string, field: string) {
  const assessment = scopedP3Evidence(value, tenant, field);
  if (!assessment) return null;
  const profile = record(record(assessment.provenance).standards_profile);
  const report = record(profile.report);
  if (profile.local_compliance_evaluated !== false || profile.execution_authorized !== false ||
      profile.input_quality !== 'caller_supplied_unverified' || report.legally_binding !== false ||
      report.profile_id !== 'YE-default' || typeof report.engine_version !== 'string' ||
      !['compliant', 'non_compliant', 'incomplete'].includes(String(report.verdict)) ||
      !Array.isArray(report.results)) return null;
  const standards = record(report.standards);
  if (!Object.keys(standards).length ||
      Object.values(standards).some(entry => record(entry).adoption !== 'reference_only')) return null;
  const clauses = report.results.map(record);
  if (!clauses.length || clauses.some(row =>
    typeof row.standard !== 'string' || !Object.prototype.hasOwnProperty.call(standards, row.standard) ||
    typeof row.clause !== 'string' ||
    !['pass', 'fail', 'not_evaluated', 'not_applicable'].includes(String(row.status)))) return null;
  // The producer's verdict must agree with its clause evidence, including no applicable clauses.
  // Mirrors the overall-verdict rule in services/soil-service/compliance_engine.py
  // (evaluate_standards: any fail -> non_compliant; else any not_evaluated, or nothing but
  // not_applicable -> incomplete; else compliant). Change both together.
  const statuses = new Set(clauses.map(row => row.status));
  const expectedVerdict = statuses.has('fail') ? 'non_compliant' :
    statuses.has('not_evaluated') || (!statuses.has('pass') && !statuses.has('fail')) ?
      'incomplete' : 'compliant';
  if (report.verdict !== expectedVerdict) return null;
  return { report, clauses };
}

export default function SoilP3Evidence({ fieldId }: { fieldId?: string | null }) {
  const tenant = useAuthStore(s => s.tenantId);
  const user = useAuthStore(s => s.user);
  const authenticated = useAuthStore(s => s.isAuthenticated && !s.isDemoMode);
  const identity = user?.id ?? user?.email;
  const scope = authenticated && tenant && identity != null && String(identity)
    ? JSON.stringify([tenant, String(identity)]) : null;
  const enabled = Boolean(scope && fieldId);
  const load = async (product: string) => {
    if (!scope || !tenant || !fieldId || getAuthScope() !== scope) throw new Error('session changed');
    const response = await soilApi.get(
      `/v1/fields/${encodeURIComponent(fieldId)}/soil/${product}`,
      { expectedAuthScope: scope },
    );
    if (getAuthScope() !== scope) throw new Error('session changed');
    const data = scopedP3Evidence(response.data, tenant, fieldId);
    if (!data) throw new Error('assessment scope mismatch');
    return data;
  };
  const drainage = useQuery({
    queryKey: ['soil-p3-drainage', scope, fieldId], queryFn: () => load('drainage-assessment'),
    enabled, retry: false, staleTime: 0, gcTime: 0,
  });
  const reclamation = useQuery({
    queryKey: ['soil-p3-reclamation', scope, fieldId], queryFn: () => load('reclamation-assessment'),
    enabled, retry: false, staleTime: 0, gcTime: 0,
  });
  if (!enabled || getAuthScope() !== scope) return null;
  const d = !drainage.isError && !drainage.isFetching ? drainage.data : undefined;
  const r = !reclamation.isError && !reclamation.isFetching ? reclamation.data : undefined;
  const provenance = record(r?.provenance);
  const gypsum = record(provenance.gypsum_scenario);
  const rate = record(gypsum.estimate).gypsum_t_per_ha;
  const capability = record(provenance.land_capability_scenario);
  const result = record(capability.result);
  const reference = tenant && fieldId ? scopedReferenceProfile(r, tenant, fieldId) : null;
  return (
    <div className="mt-2 rounded-xl border p-2 text-[11px]" style={{ borderColor: T.line, color: T.muted }}
      data-testid="soil-p3-evidence">
      <div className="font-bold" style={{ color: T.ink }}>أدلة الصرف والاستصلاح المحفوظة — قراءة فقط</div>
      <div>الصرف: {drainage.isFetching ? 'جارٍ القراءة' : d ? text(d.drainage_need) : 'لا تقييم متاح أو تعذرت قراءته'}</div>
      {d && <div>مرجع المنتج: {text(d.product_id)} · الإصدار: {text(d.assessment_version)}</div>}
      {d && strings(d.limitations).length > 0 && <div>قيود: {strings(d.limitations).join('، ')}</div>}
      <div>الاستصلاح: {reclamation.isFetching ? 'جارٍ القراءة' : r ? text(r.reclamation_priority) : 'لا تقييم متاح أو تعذرت قراءته'}</div>
      {r && <div>مرجع المنتج: {text(r.product_id)} · الإصدار: {text(r.assessment_version)}</div>}
      {r && strings(r.blocked_actions).length > 0 && <div>محجوب: {strings(r.blocked_actions).join('، ')}</div>}
      {r && gypsum.status === 'estimated' && gypsum.execution_authorized === false &&
        gypsum.local_compliance_evaluated === false && typeof rate === 'number' && Number.isFinite(rate) && rate >= 0 &&
        <div>تقدير نظري للجبس: {rate} طن/هكتار · {text(gypsum.input_basis)} · {text(gypsum.source_ref)}</div>}
      {r && gypsum.status === 'not_evaluated' && <div>الجبس غير مقيم: {text(gypsum.reason)}</div>}
      {r && capability.status === 'estimated' && capability.execution_authorized === false &&
        capability.local_compliance_evaluated === false && result.complete === true &&
        <div>تصنيف إرشادي: {text(result.capability_class)} · {text(result.standard)}</div>}
      {r && capability.status === 'incomplete' && <div>تصنيف القدرة الزراعية غير مكتمل</div>}
      {reference && <details className="mt-1" data-testid="soil-p3-reference-profile">
        <summary>مقارنة مرجعية غير ملزمة: {text(reference.report.profile_id)} · {text(reference.report.engine_version)}</summary>
        <div>نتيجة المقارنة الفنية: {reference.report.verdict === 'non_compliant' ? 'تجاوز حد مرجعي' :
          reference.report.verdict === 'compliant' ? 'ضمن الحدود المرجعية المقيمة' : 'أدلة غير مكتملة'}</div>
        <div>مدخلات مقدمة من المستدعي وغير متحقق منها بصورة مستقلة.</div>
        <div>تاريخ التقييم المرجعي: {text(reference.report.evaluated_on)}</div>
        {reference.clauses.map((clause, index) => {
          const evidence = record(clause.evidence);
          const observed = record(evidence.observed);
          const limit = record(evidence.limit);
          // Keep the issuer's validity separate from the local adoption decision.
          // These are stored producer fields, not a fresh legal evaluation.
          const standard = record(record(reference.report.standards)[String(clause.standard)]);
          const validity = standard.in_force_on_evaluation_date === true ? 'سارٍ في تاريخ التقييم' :
            standard.in_force_on_evaluation_date === false ? 'غير سارٍ في تاريخ التقييم' :
            'السريان في تاريخ التقييم غير متاح';
          // The registry emits a boolean, never a region name. Empty required_method
          // explicitly means no machine-enforced method, not missing metadata.
          const calibration = limit.calibrated_for_region === true ? 'معاير للمنطقة' :
            limit.calibrated_for_region === false ? 'غير معاير للمنطقة' : 'غير متاح';
          const method = limit.required_method === '' ? 'لا توجد طريقة إلزامية مسجلة' : text(limit.required_method);
          const status = clause.status === 'pass' ? 'ضمن المرجع' : clause.status === 'fail' ? 'تجاوز المرجع' :
            clause.status === 'not_applicable' ? 'غير منطبق' : 'غير مقيم';
          return <div key={index} className="mt-1">
            {text(clause.standard)} · {text(clause.clause)} · {status}
            <div>حالة المعيار لدى المُصدر: {text(standard.validity)} · {validity}</div>
            <div>نافذة السريان: {text(standard.effective_from)} — {text(standard.effective_to)}</div>
            <div>الاعتماد المحلي: مرجعي فقط — لا اعتماد محلي</div>
            <div>مصدر البند: {text(limit.source)}</div>
            <div>طريقة القياس المطلوبة: {method}</div>
            <div>المعايرة الإقليمية: {calibration}</div>
            {typeof observed.value === 'number' && Number.isFinite(observed.value) &&
              <div>القياس: {observed.value} {text(observed.unit)} · المصدر: {text(observed.source)} · {text(observed.observed_on)}</div>}
            <div>سبب الحكم: {text(clause.reason)}</div>
          </div>;
        })}
      </details>}
      {r && !reference && provenance.standards_profile != null &&
        <div>تعذر التحقق من شكل المقارنة المرجعية المحفوظة.</div>}
      <div>لا اعتماد محلي أو إذن بتنفيذ الاستصلاح من هذه البطاقة.</div>
    </div>
  );
}
