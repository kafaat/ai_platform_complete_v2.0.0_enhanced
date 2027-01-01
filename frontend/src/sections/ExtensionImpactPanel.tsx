import { useEffect, useRef, useState } from 'react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { assertInspectionSession, inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { canAccess, normalizeRole } from '../lib/permissions';
import { asApiError } from '../services/api/auth';
import {
  fetchExtensionReport, reviewExtensionReport, withdrawExtensionConsent, metricKeys,
  contrasts, type Cohort, type OwnerEconomics, type SeasonalPlan, type ExtensionReport, type Impact, type Metric, type Verdict,
} from '../services/api/extensionImpact';

const statusLabels = {
  unregistered: 'لم يُسجَّل الحقل في برنامج الإرشاد لهذا الموسم',
  pending: 'بانتظار المراجعة', reviewed: 'تمت المراجعة', disputed: 'اعترض المراجع على النتيجة',
};
const eventLabels = new Map(Object.entries({
  register: 'تسجيل الحقل', consent: 'إذن المشاركة', recommendation: 'التوصية', response: 'رد المزارع',
  verification: 'التحقق من التنفيذ', sensor_coverage: 'نطاق المستشعر', flow_meter: 'عداد التدفق',
  soil_plan: 'خطة التسميد', pest_visit: 'زيارة فحص الآفات', baseline: 'خط الأساس',
  impact: 'حساب الأثر', review: 'المراجعة',
}));
const metricLabels: Record<Metric, string> = {
  yield_kg_ha: 'الغلة (كجم/هكتار)', withdrawal_m3_ha: 'المياه المسحوبة (م³/هكتار)',
  pumping_kwh_ha: 'طاقة الضخ (ك.و.س/هكتار)', kg_per_m3: 'إنتاجية المياه (كجم/م³)',
  kg_per_kwh: 'إنتاجية الطاقة (كجم/ك.و.س)', kwh_per_m3: 'طاقة الضخ لكل متر مكعب (ك.و.س/م³)',
  margin_per_ha: 'الهامش لكل هكتار', pumping_kg_co2e_ha: 'تقدير انبعاثات كهرباء ضخ الشبكة (كجم مكافئ CO₂/هكتار)',
};
const comparisons = [
  { title: 'الحقل', keys: ['baseline', 'current', 'change'] },
  { title: 'الحقل الضابط', keys: ['control_baseline', 'control', 'control_change'] },
  { title: 'مقارنة التغيّر', keys: ['change', 'control_change', 'difference_in_differences'] },
] as const;
const format = new Intl.NumberFormat('en', { maximumSignificantDigits: 7, useGrouping: false });
const button = 'rounded-xl border border-slate-600 px-4 py-2 hover:border-emerald-400 disabled:opacity-50';

function ImpactTable({ impact }: { impact: Impact }) {
  const [index, setIndex] = useState(0);
  const comparison = comparisons[index];
  return <>
    <p className="text-slate-300">تغطية القياسات {impact.status === 'complete' ? 'مكتملة' : 'جزئية'}.
      {' '}هذه بيانات مبلّغ عنها. الفروق وحدها لا تثبت أن الإرشاد سبّب التغيّر أو وفّر المياه للحوض.</p>
    <p className="text-slate-300">عدد أزواج الحقول المتطابقة في خصائص المقارنة {impact.matched_pairs}.
      {' '}الحد الأدنى للتكرارات في تصميم التجربة {impact.trial_min_replications}.</p>
    <div className="flex flex-wrap gap-2">
      {comparisons.map((mode, i) => <button type="button" className={button + ' aria-pressed:bg-emerald-900'}
        key={mode.title} aria-pressed={i === index} onClick={() => setIndex(i)}>{mode.title}</button>)}
    </div>
    <div className="overflow-x-auto">
      <table className="w-full text-start tabular-nums">
        <caption className="pb-2 text-start text-slate-300">
          {index === 2 ? 'فرق التغيّرين يطرح تغيّر الحقل الضابط من تغيّر الحقل محل الدراسة.' : 'التغيّر يساوي النتيجة بعد التدخل مطروحًا منها خط الأساس.'}
          {' '}الشرطة تعني أن القيمة غير متاحة.
        </caption>
        <thead><tr>{['المؤشر', ...(index === 2 ? ['تغيّر الحقل', 'تغيّر الضابط', 'فرق التغيّرين'] :
          ['خط الأساس', 'بعد التدخل', 'التغيّر'])].map(label =>
          <th key={label} scope="col" className="p-2 text-start text-emerald-200">{label}</th>)}</tr></thead>
        <tbody>{metricKeys.map(key => <tr key={key} className="border-t border-slate-800">
          <th scope="row" className="p-2 text-start font-normal">{metricLabels[key]}
            {key === 'margin_per_ha' && impact.currency && <> (<bdi>{impact.currency}</bdi>)</>}</th>
          {comparison.keys.map(period => <td className="p-2 text-start" key={period}>
            <bdi dir="ltr" title={impact[period][key]?.toString()}>
              {impact[period][key] == null ? '—' : format.format(impact[period][key])}
            </bdi>
          </td>)}
        </tr>)}</tbody>
      </table>
    </div>
  </>;
}

const blockedReasons = new Map(Object.entries({
  season_calendar_required: 'لم تكتمل تواريخ المواسم.',
  non_overlapping_seasons: 'لا تتداخل مواسم الحقول المقارنة.',
  insufficient_replication: 'لم يكتمل الحد الأدنى من الأزواج في كل مجموعة.',
  current_reviewed_pairs_required: 'تحتاج بعض الأزواج إلى أدلة سارية ومراجعة مكتملة.',
  distinct_fields_and_farmers_required: 'تكرّر حقل أو مزارع في العينة.',
  matched_periods_crop_soil_irrigation_required: 'تختلف الفترات أو المحاصيل أو التربة أو طرق الري.',
  mixed_currencies: 'تختلف العملات بين الأزواج.',
  reused_observation: 'تكرّر مرجع قياس بين الأزواج.',
  inconsistent_emissions_factor: 'تختلف قيم معامل الانبعاثات للمرجع نفسه.',
}));

function CohortView({ cohort }: { cohort: Cohort }) {
  const { network, comparison } = cohort;
  const { matched_pairs } = comparison;
  return <section className="space-y-2 border-t border-slate-800 pt-3">
    <h3 className="font-bold">مجموعة الإرشاد <bdi>{cohort.group_id}</bdi></h3>
    <p>المزارعون {network.farmer_count} · القادة {network.lead_count} · الأعضاء {network.member_count}</p>
    {network.lead_fields.length > 0 && <details>
      <summary className="cursor-pointer">الحقول الإرشادية ومواسمها</summary>
      <ul>{network.lead_fields.map(field => <li key={JSON.stringify([field.field_id, field.season_id])}>
        <bdi>{field.field_id}</bdi> · <bdi>{field.season_id}</bdi>
      </li>)}</ul>
    </details>}
    <p>سجلات الحقول والمواسم {network.registered_fields} · تلقت توصية {network.recommended_fields}
      {' '}· وافقت عليها {network.accepted_fields} · ثبت التنفيذ {network.observed_fields}</p>
    <p>نسبة التنفيذ من السجلات التي تلقت توصية {network.adoption_rate === null ? '—' :
      <bdi dir="ltr">{format.format(network.adoption_rate * 100)}%</bdi>}</p>
    <p>الأزواج المتطابقة <bdi>B {matched_pairs.B}</bdi> · <bdi>C {matched_pairs.C}</bdi>
      {' '}· الحد الأدنى لكل مجموعة {comparison.min_replications}</p>
    {comparison.status === 'blocked' ? <p className="text-amber-200">المقارنة معلّقة.{' '}
      {blockedReasons.get(comparison.reason ?? '') ?? 'تحقّق من بيانات المجموعة.'}</p> :
      <div className="overflow-x-auto">
        {comparison.exposure_status === 'attested' ? <details>
          <summary>تحليل الحساسية بعد توثيق استخدام الأجهزة والمتابعة</summary>
          <p>تلقّت المجموعتان الإرشاد المعتاد، ووُثّقت متابعة إضافية في C. يبيّن النطاق تغيّر فرق C − B عند حذف زوج واحد في كل مرة. لا يمثل فترة ثقة.</p>
          <ul>{metricKeys.map(key => {
            const row = comparison.sensitivity?.[key];
            return row && <li key={key}>{metricLabels[key]} · النطاق <bdi>{format.format(row.C_minus_B_min)} … {format.format(row.C_minus_B_max)}</bdi>
              {' '}· الانحراف المعياري <bdi>B {format.format(row.B_sd)} · C {format.format(row.C_sd)}</bdi></li>;
          })}</ul>
        </details> : <p>A حقول ضابطة. يصف الرمزان B وC المجموعة المسجّلة فقط. لم يُتحقّق من استخدام الأجهزة أو اختلاف الإرشاد بين المجموعتين.</p>}
        <table className="w-full tabular-nums">
          <caption className="text-start text-slate-300">متوسط الفروق بين التغيّرات لكل زوج بحسب المجموعة المسجّلة.
            {' '}المقارنة وصفية ولا تثبت السببية. الشرطة تعني نقص القياسات.</caption>
          <thead><tr><th scope="col" className="text-start">المؤشر</th>
            {['B − A', 'C − A', 'C − B'].map(title => <th key={title} scope="col" dir="ltr">{title}</th>)}
          </tr></thead>
          <tbody>{metricKeys.map(key => {
            const values = comparison.metrics[key];
            return <tr key={key} className="border-t border-slate-800">
              <th scope="row" className="py-2 text-start font-normal">{metricLabels[key]}
                {key === 'margin_per_ha' && comparison.currency && <> (<bdi>{comparison.currency}</bdi>)</>}</th>
              {contrasts.map(contrast => <td key={contrast} dir="ltr" className="p-2 text-center">
                {values ? format.format(values[contrast]) : '—'}
              </td>)}
            </tr>;
          })}</tbody>
        </table>
      </div>}
  </section>;
}

function Bookings({ economics }: { economics: OwnerEconomics }) {
  const { task_bookings, pump_registry, emissions } = economics;
  return <section className="space-y-2 border-t border-slate-800 pt-3">
    <h3 className="font-bold">قيود المهمة وقراءات الضخ</h3>
    {task_bookings.length > 0 && <div className="overflow-x-auto">
      <table className="w-full text-start tabular-nums">
        <caption className="text-start text-slate-300">الهامش الدفتري يخص القيود المرتبطة بالمهمة ولا يثبت الربح الناتج عن التدخل.
          {' '}الشرطة تعني غياب القيد.</caption>
        <thead><tr>{['العملة', 'الإيراد', 'التكلفة', 'الهامش'].map(title =>
          <th key={title} className="p-2 text-start" scope="col">{title}</th>)}</tr></thead>
        <tbody>{task_bookings.map(row => <tr key={row.currency} className="border-t border-slate-800">
          <th className="p-2 text-start" scope="row"><bdi>{row.currency}</bdi></th>
          {(['income', 'cost', 'booked_margin'] as const).map(key =>
            <td key={key} className="p-2"><bdi dir="ltr">{row[key] ?? '—'}</bdi></td>)}
        </tr>)}</tbody>
      </table>
    </div>}
    {task_bookings.map(row => row.booked_return_on_cost_pct != null && <p key={row.currency}>
      العائد الدفتري على تكلفة المهمة <bdi>{row.currency} {row.booked_return_on_cost_pct}%</bdi>
    </p>)}
    {emissions && <div>
      <p>انبعاثات الأنشطة المسجلة للمهمة فقط · كجم مكافئ ثاني أكسيد الكربون</p>
      <p>الديزل {emissions.diesel_kg_co2e ?? '—'} · الأسمدة {emissions.fertilizer_kg_co2e ?? '—'} · كهرباء الضخ {emissions.grid_kg_co2e ?? '—'}</p>
      <p>المجموع التقديري للمصادر المسجّلة {format.format(emissions.covered_total_kg_co2e)}. الشرطة تعني غياب القياس.</p>
    </div>}
    {pump_registry && <p>قراءات الضخ المطابقة عند التسجيل {pump_registry.matched_readings}
      {' '}· إصدار السجل <bdi>{pump_registry.revision}</bdi></p>}
  </section>;
}

const stages = new Map(Object.entries({ initial: 'البداية', development: 'التطور', mid: 'منتصف الموسم', late: 'نهاية الموسم' }));

function Nutrition({ plan }: { plan: SeasonalPlan }) {
  return <section className="space-y-2 border-t border-slate-800 pt-3">
    <h3 className="font-bold">خطة التسميد الموسمية · <bdi>{plan.crop}</bdi></h3>
    <p>هذه نسخة تاريخية ولا تؤكد صلاحية التحليل اليوم. الغلة المستهدفة {format.format(plan.target_yield_t_ha)} طن/هكتار. الخطة تقديرية وتتطلب مراجعة المهندس الزراعي قبل التنفيذ.</p>
    {plan.balances.map(({ assumptions, product_kg_ha, uptake_curve }) =>
      <details key={assumptions.nutrient_basis}>
        <summary className="cursor-pointer">
          <bdi>{assumptions.nutrient_basis}</bdi> بتركيز {assumptions.fertilizer_grade_pct}% · {product_kg_ha} كجم منتج/هكتار
        </summary>
        <p>مرجع إمداد التربة <bdi>{assumptions.supply_reference}</bdi></p>
        <ul>{uptake_curve.stages.map(item => <li key={item.stage}>
          {stages.get(item.stage) ?? item.stage} · {item.budget_product_kg_ha} كجم منتج/هكتار
        </li>)}</ul>
      </details>)}
    <details><summary className="cursor-pointer">مراجع التحاليل</summary>
      {Object.entries(plan.evidence_ids).map(([key, id]) => <p key={key}><bdi>{key}</bdi> · <bdi>{id}</bdi></p>)}
    </details>
  </section>;
}

function Evidence({ report }: { report: ExtensionReport }) {
  return <>
    <p role="status">{statusLabels[report.review_status]} · الإصدار {report.revision}</p>
    <p>{report.consent_active ? 'إذن المشاركة ساري' : 'إذن المشاركة غير ساري'}</p>
    {report.impact && !report.impact_evidence_current && <p role="note" className="text-amber-200">
      لم تعد المقارنة توافق الأدلة أو قواعد الحساب الحالية. تُعرض كما سُجّلت، ولا يمكن اعتمادها قبل التحقق مجدداً.</p>}
    {report.impact ? <ImpactTable impact={report.impact} /> : <p>لا تتوفر مقارنة للأثر في هذا السجل.</p>}
    <details>
      <summary className="cursor-pointer">سجل الأدلة ({report.events.length})</summary>
      <ol>{report.events.map(event => <li key={event.event_id} className="border-b border-slate-800 py-2 last:border-b-0">
        {event.revision} · {eventLabels.get(event.kind) ?? event.kind} · <time dateTime={event.recorded_at}>
          {new Date(event.recorded_at).toLocaleString('ar')}
        </time> · <bdi className="break-all font-mono text-xs">{event.event_id}</bdi>
      </li>)}</ol>
    </details>
  </>;
}

export default function ExtensionImpactPanel({ fieldId, seasonId }: { fieldId: string; seasonId?: string | null }) {
  const identity = useAuthSessionQueryIdentity();
  const context = inspectionScope(identity, useAuthStore(s => s.token));
  if (import.meta.env.VITE_EXTENSION_EVIDENCE !== 'true' || !fieldId || !context || !canAccess(identity?.[2] ?? undefined, 'analytics')) return null;
  if (!seasonId?.trim()) return <p>اختر موسمًا لعرض أدلة أثر الإرشاد.</p>;
  return <ScopedImpact key={JSON.stringify([identity, fieldId, seasonId])}
    context={context} fieldId={fieldId} seasonId={seasonId} />;
}

function ScopedImpact({ fieldId, seasonId, context }: { fieldId: string; seasonId: string; context: InspectionScope }) {
  const [report, setReport] = useState<ExtensionReport | null>(null);
  const [exposureRef, setExposureRef] = useState('');
  const [reason, setReason] = useState('');
  const canWithdraw = normalizeRole(context.session[2]) === 'owner' && report?.consent_active === true
    && !!report.reviewer_id && !!report.expires_at;
  const validReason = Array.from(reason.trim()).length >= 3 && !/\p{Cc}/u.test(reason);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  // This component is keyed by the exact authenticated session, field and season.
  // A failed reread must not discard a confirmed receipt or the latest displayed revision.
  const revisionFloor = useRef(0);
  useEffect(() => () => request.current?.abort(), []);

  // Keep the manual inspection out of the shared query cache. Re-read after every write.
  async function inspect(action?: Verdict | 'withdraw') {
    const withdrawing = action === 'withdraw';
    if (request.current || (withdrawing ? !canWithdraw : action && !validReason)) return;
    const controller = new AbortController();
    request.current = controller;
    const scope = { fieldId, seasonId, expectedAuthScope: context.authScope, signal: controller.signal };
    setBusy(true);
    setError('');
    setReport(null);
    setReason('');
    setExposureRef('');
    try {
      assertInspectionSession(context);
      if (action && report) {
        if (withdrawing && report.reviewer_id) {
          const savedRevision = await withdrawExtensionConsent(scope, report.revision, report.reviewer_id);
          revisionFloor.current = Math.max(revisionFloor.current, savedRevision);
        } else if (action !== 'withdraw') {
          const exposure = action === 'reviewed' && report.reviewable_arm && exposureRef.trim()
            ? {exposure_arm: report.reviewable_arm, exposure_ref: exposureRef.trim()} : undefined;
          await reviewExtensionReport(scope, report.revision, action, reason.trim(), exposure);
          revisionFloor.current = Math.max(revisionFloor.current, report.revision + 1);
        }
        assertInspectionSession(context);
        if (scope.signal.aborted) return;
      }
      const result = await fetchExtensionReport(scope);
      assertInspectionSession(context);
      // The server can allow a stale-page withdrawal at a later revision. Do not display
      // a replica read that predates that receipt, and never repeat the write automatically.
      if (result.revision < revisionFloor.current) throw new Error('Stale extension record');
      if (!scope.signal.aborted) {
        revisionFloor.current = result.revision;
        setReport(result);
      }
    } catch (e) {
      const status = asApiError(e).response?.status;
      if (!scope.signal.aborted) setError(
        status === 401 || status === 403 ? 'لا تملك صلاحية هذا الإجراء.' :
        status === 404 ? 'سجل الإرشاد غير متاح لهذا الحقل والموسم.' :
        status === 409 ? 'تغيّر السجل. أعد تحميل الأدلة قبل أي إجراء جديد.' :
        withdrawing ? 'تعذّر تأكيد حالة الإذن. أعد قراءة السجل قبل أي محاولة جديدة.' :
        action ? 'تعذّر تأكيد حالة المراجعة. أعد قراءة السجل قبل أي محاولة جديدة.' :
        'تعذّر التحقق من أدلة الحقل والموسم. أعد المحاولة.');
    } finally {
      if (request.current === controller) request.current = null;
      if (!scope.signal.aborted) setBusy(false);
    }
  }

  return <section aria-label="مراجعة أثر الإرشاد" dir="rtl"
    className="min-w-0 space-y-4 rounded-2xl border border-slate-800 bg-slate-950/70 p-5 text-sm text-slate-100">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h2 className="text-base font-bold">أثر الإرشاد في موسم <bdi>{seasonId}</bdi></h2>
      <button type="button" className={button} disabled={busy} onClick={() => void inspect()}>
        {busy ? 'جارٍ التحقق…' : report ? 'تحديث الأدلة' : 'عرض الأدلة'}
      </button>
    </div>
    {error && <p role="alert" className="text-amber-200">{error}</p>}
    {report && <Evidence report={report} />}
    {normalizeRole(context.session[2]) === 'owner' && report && <>
      {report.impact?.owner_economics && <Bookings economics={report.impact.owner_economics} />}
      {report.seasonal_plan && <Nutrition plan={report.seasonal_plan} />}
      {report.cohort && <CohortView cohort={report.cohort} />}
    </>}
    {canWithdraw && report && <fieldset className="space-y-2 border-t border-slate-800 pt-3">
      <legend>سحب إذن مشاركة سجل الموسم</legend>
      <p>المراجع <bdi>{report.reviewer_id}</bdi>. يؤدي السحب إلى منع مراجعته وقراءته اللاحقتين مع حفظ التاريخ.</p>
      <button type="button" className={button} onClick={() => void inspect('withdraw')}>سحب إذن المشاركة نيابةً عن المزارع</button>
    </fieldset>}
    {report?.can_review === true && report.consent_active && report.review_status === 'pending' && report.impact &&
      <fieldset className="space-y-3 border-t border-slate-800 pt-3">
        <legend>مراجعة مستقلة للإصدار {report.revision}</legend>
        <p>تُسجَّل المراجعة على هذه النسخة من الأدلة فقط. يظل القبول الميداني منفصلًا.</p>
        {report.reviewable_arm && <label className="block">
          مرجع شهادة مستقلة اختياري لاستخدام الأجهزة {report.reviewable_arm === 'C' ? 'مع متابعة إضافية' : 'مع الإرشاد المعتاد فقط'}
          <input type="text" maxLength={50} className="mt-1 block w-full rounded-lg border border-slate-600 bg-slate-900 p-2"
            value={exposureRef} onChange={event => setExposureRef(event.target.value)} />
        </label>}
        <label>سبب الحكم (من 3 إلى 500 حرف)
          <input type="text" maxLength={500} className="mt-1 block w-full rounded-lg border border-slate-600 bg-slate-900 p-2"
            value={reason} onChange={event => setReason(event.target.value)} />
        </label>
        <div className="flex flex-wrap gap-2">
          <button type="button" className={button} disabled={!validReason}
            onClick={() => void inspect('reviewed')}>تسجيل إتمام المراجعة</button>
          <button type="button" className={button} disabled={!validReason}
            onClick={() => void inspect('disputed')}>تسجيل اعتراض</button>
        </div>
      </fieldset>}
  </section>;
}
