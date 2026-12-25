import { useQuery } from '@tanstack/react-query';
import { useAuthStore, useAuthSessionQueryIdentity } from '../../hooks/useAuth';
import { getAccessToken, getAuthScope } from '../../lib/authStorage';
import { soilApi } from '../../services/api/client';
import { T } from '../ds';
import { referenceClauseLimit } from './referenceClauseLimit';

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

type EvidenceQueryState = { data?: unknown; isError: boolean; isFetching: boolean; isPlaceholderData: boolean };
export function currentP3Evidence(query: EvidenceQueryState, tenant: string, field: string): RecordValue | null {
  if (query.isError || query.isFetching || query.isPlaceholderData) return null;
  return scopedP3Evidence(query.data, tenant, field);
}

export function scopedReclamationEconomics(value: unknown, tenant: string, field: string) {
  const product = scopedP3Evidence(value, tenant, field);
  if (!product || record(product.provenance).not_a_financial_guarantee !== true ||
      typeof product.currency !== 'string' || !product.currency.trim() ||
      typeof product.generated_at !== 'string' || !product.generated_at.trim() ||
      !Array.isArray(product.scenarios) || product.scenarios.length !== 3) return null;
  const scenarios = product.scenarios.map(record);
  const names = new Set(scenarios.map(row => row.name));
  if (names.size !== 3 || !['minimum', 'balanced', 'full'].every(name => names.has(name))) return null;
  const finite = (n: unknown) => typeof n === 'number' && Number.isFinite(n);
  const nonnegative = (n: unknown) => typeof n === 'number' && Number.isFinite(n) && n >= 0;
  if (scenarios.some(row => !nonnegative(row.capex) || !nonnegative(row.annual_opex) ||
      !nonnegative(row.expected_annual_benefit) || !finite(row.npv) ||
      !finite(row.risk_adjusted_npv) || !(row.payback_years === null || nonnegative(row.payback_years)))) return null;
  if (product.recommended_scenario !== null && !names.has(product.recommended_scenario)) return null;
  return { product, scenarios };
}

export function reclamationOwnerSourceStatus(product: RecordValue, key: 'gypsum_quantity_source' | 'drainage_quantity_source') {
  const provenance = record(product.provenance);
  const source = record(provenance[key]);
  const status = record(provenance.owner_source_readback)[key];
  if (source.execution_authorized !== false || source.local_compliance_evaluated !== false ||
      typeof source.product_id !== 'string' || !source.product_id.trim() ||
      typeof source.assessment_content_digest !== 'string' || !/^[a-f0-9]{64}$/.test(source.assessment_content_digest)) return 'unproven';
  return status === 'matched_at_read' || status === 'changed' || status === 'missing' ? status : 'unproven';
}

export function reclamationDrainageCostBasis(product: RecordValue): string {
  const provenance = record(product.provenance);
  const basis = record(provenance.drainage_cost_basis);
  const source = record(provenance.drainage_quantity_source);
  if ('drainage_quantity_source' in provenance) {
    if (!('drainage_cost_basis' in provenance) &&
        source.cost_basis === 'caller_supplied_allowance_per_hectare' &&
        typeof source.drainage_required === 'boolean' &&
        typeof source.product_id === 'string' && source.product_id.trim() &&
        source.engineering_design === false && source.requires_field_verification === true &&
        source.execution_authorized === false && source.local_compliance_evaluated === false) {
      return source.drainage_required
        ? 'مخصص تكلفة الصرف مستند إلى تقييم محفوظ وأسعار مقدمة من المستدعي — يتطلب تحققًا ميدانيًا'
        : 'عدم احتساب مخصص الصرف مستند إلى تقييم محفوظ — يتطلب تحققًا ميدانيًا';
    }
  } else if (basis.source === 'caller_asserted' && basis.input_quality === 'caller_supplied_unverified' &&
      basis.execution_authorized === false && basis.local_compliance_evaluated === false &&
      typeof basis.drainage_required === 'boolean') {
    return basis.drainage_required
      ? 'مخصص الصرف مبني على افتراض تخطيطي غير متحقق منه'
      : 'عدم احتساب مخصص الصرف افتراض تخطيطي غير متحقق منه، وليس إثباتًا لعدم الحاجة للصرف';
  }
  return 'أساس تكلفة الصرف غير مثبت؛ لا يُستنتج من التكلفة الصفرية عدم الحاجة للصرف';
}

const ownerSourceLabels = {
  matched_at_read: 'تطابق المصدر وقت القراءة فقط',
  changed: 'تغير المصدر منذ الحساب — يلزم إعادة التقييم',
  missing: 'المصدر غير موجود عند القراءة',
  unproven: 'مطابقة المصدر غير مثبتة',
} as const;

export function reclamationDrainageSourceStatus(product: RecordValue) {
  const provenance = record(product.provenance);
  const status = record(provenance.owner_source_readback).drainage_assessment_source;
  // The owner says `changed` here when the field has a stored drainage assessment by now.
  if (provenance.drainage_need_source === 'caller_asserted') {
    return status === 'changed' ? 'caller_assertion_superseded' : 'caller_asserted';
  }
  if (provenance.drainage_need_source !== 'stored_drainage_assessment' ||
      typeof provenance.drainage_assessment_product_id !== 'string' ||
      !provenance.drainage_assessment_product_id.trim() ||
      typeof provenance.drainage_assessment_snapshot_digest !== 'string' ||
      !/^[a-f0-9]{64}$/.test(provenance.drainage_assessment_snapshot_digest)) return 'unproven';
  return status === 'matched_at_read' || status === 'changed' || status === 'missing' ? status : 'unproven';
}

export function reclamationDrainageSourceLabel(product: RecordValue): string {
  const status = reclamationDrainageSourceStatus(product);
  if (status === 'caller_asserted') return 'احتياج الصرف مبني على افتراض غير متحقق منه';
  if (status === 'caller_assertion_superseded') {
    return 'احتياج الصرف مبني على افتراض غير متحقق منه، وللحقل الآن تقييم صرف محفوظ — يلزم إعادة التقييم';
  }
  return ownerSourceLabels[status];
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
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const tenant = session?.[0];
  const scope = session ? JSON.stringify([session[0], String(session[1])]) : null;
  const sessionMatches = () => {
    const state = useAuthStore.getState();
    return Boolean(session && scope && token && tenant &&
      state.isAuthenticated && !state.isDemoMode && state.token === token &&
      state.tenantId === tenant && (state.user?.id ?? state.user?.email ?? null) === session[1] &&
      (state.user?.role ?? null) === session[2] &&
      getAccessToken() === token && getAuthScope() === scope);
  };
  const enabled = Boolean(fieldId && sessionMatches());
  const load = async (product: string, signal: AbortSignal) => {
    if (!scope || !tenant || !fieldId || signal.aborted || !sessionMatches()) throw new Error('session changed');
    const response = await soilApi.get(
      `/v1/fields/${encodeURIComponent(fieldId)}/soil/${product}`,
      { signal, expectedAuthScope: scope },
    );
    if (signal.aborted || !sessionMatches()) throw new Error('session changed');
    const data = scopedP3Evidence(response.data, tenant, fieldId);
    if (!data) throw new Error('assessment scope mismatch');
    return data;
  };
  const drainage = useQuery({
    queryKey: ['soil-p3-drainage', scope, fieldId, session],
    queryFn: ({ signal }) => load('drainage-assessment', signal),
    enabled, retry: false, staleTime: 0, gcTime: 0,
  });
  const reclamation = useQuery({
    queryKey: ['soil-p3-reclamation', scope, fieldId, session],
    queryFn: ({ signal }) => load('reclamation-assessment', signal),
    enabled, retry: false, staleTime: 0, gcTime: 0,
  });
  const economics = useQuery({
    queryKey: ['soil-p3-economics', scope, fieldId, session],
    queryFn: ({ signal }) => load('reclamation-economics', signal),
    enabled, retry: false, staleTime: 0, gcTime: 0,
  });
  if (!enabled || !sessionMatches()) return null;
  const economicEvidence = tenant && fieldId && !economics.isError && !economics.isFetching &&
    !economics.isPlaceholderData ? scopedReclamationEconomics(economics.data, tenant, fieldId) : null;
  // Recheck the render-time scope even for cached data; a placeholder is not owner evidence.
  const d = tenant && fieldId ? currentP3Evidence(drainage, tenant, fieldId) : null;
  const r = tenant && fieldId ? currentP3Evidence(reclamation, tenant, fieldId) : null;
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
      {r && <div data-testid="soil-p3-reclamation-drainage-readback">حالة دليل الصرف عند القراءة: {reclamationDrainageSourceLabel(r)}</div>}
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
            <div>الحد المرجعي المحفوظ: {referenceClauseLimit(limit) ?? 'غير متاح'}</div>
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
      <div className="mt-1 font-bold" style={{ color: T.ink }}>جدوى الاستصلاح المحفوظة — تقدير تخطيطي</div>
      {economics.isFetching ? <div>جارٍ القراءة</div> : economicEvidence ? (
        <div data-testid="soil-p3-economics-evidence">
          <div>مرجع المنتج: {text(economicEvidence.product.product_id)} · تاريخ الحساب: {text(economicEvidence.product.generated_at)}</div>
          <div>هذه نتيجة حساب محفوظة وليست تحققًا من سريان الأدلة أو ضمانًا ماليًا.</div>
          <div data-testid="soil-p3-drainage-cost-basis">{reclamationDrainageCostBasis(economicEvidence.product)}</div>
          {economicEvidence.scenarios.map(row => <div key={String(row.name)} className="mt-1">
            <div>{row.name === 'minimum' ? 'الحد الأدنى' : row.name === 'balanced' ? 'المتوازن' : 'الشامل'}</div>
            <div>التأسيس: {String(row.capex)} · التشغيل السنوي: {String(row.annual_opex)} · العائد السنوي المتوقع: {String(row.expected_annual_benefit)} {text(economicEvidence.product.currency)}</div>
            <div>صافي القيمة الحالية: {String(row.npv)} · المعدل بالمخاطر: {String(row.risk_adjusted_npv)} {text(economicEvidence.product.currency)}</div>
            <div>فترة الاسترداد: {row.payback_years === null ? 'غير متاحة' : String(row.payback_years) + ' سنة'}</div>
          </div>)}
          {(['gypsum_quantity_source', 'drainage_quantity_source'] as const).map(key => {
            const source = record(record(economicEvidence.product.provenance)[key]);
            return source.execution_authorized === false && source.local_compliance_evaluated === false &&
              typeof source.product_id === 'string' && source.product_id.trim() ? (
              <div key={key}>مرجع {key === 'gypsum_quantity_source' ? 'الجبس' : 'الصرف'} عند الحساب: {text(source.product_id)} · {text(source.assessment_version)}
                <div data-testid={`soil-p3-readback-${key}`}>حالة المصدر: {ownerSourceLabels[reclamationOwnerSourceStatus(economicEvidence.product, key)]}</div>
              </div>
            ) : null;
          })}
        </div>
      ) : <div>لا جدوى محفوظة متاحة أو تعذرت قراءتها والتحقق من نطاقها.</div>}
      <div>لا اعتماد محلي أو إذن بتنفيذ الاستصلاح من هذه البطاقة.</div>
    </div>
  );
}
