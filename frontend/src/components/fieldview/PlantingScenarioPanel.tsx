import { useEffect, useRef, useState } from 'react';
import { comparePlanting, type CropSuitabilityInput, type PlantingContext } from '../../hooks/useCropPropagation';
import { fmtNum, type CropSuitabilityResponse, type PlantingComparisonRow, type PlantingFieldEvidence } from '../../lib/cropPropagation';
import PlantingScenarioForm from './PlantingScenarioForm';
import PlantingZoneMap, { plantingStatus } from './PlantingZoneMap';

const goals = {
  water: 'تقليل الاحتياج إلى الماء',
  profit: 'الهامش الموسمي',
  return_per_m3: 'العائد لكل متر مكعب',
  npv: 'صافي القيمة الحالية',
};

const reasons: Record<string, string> = {
  owner_season: 'تواريخ الموسم أو طريقة الري المسجّلة',
  owner_area: 'مساحة الحقل المسجّلة', owner_surface: 'ملوحة السطح المعتمدة', owner_water: 'تحليل ماء الري المعتمد',
  verified_drainage: 'توثيق كفاية الصرف', temperature: 'حرارة الموسم', temperature_range: 'النطاق الحراري',
  severe_ecw_review: 'ملوحة ماء مرتفعة', sodicity_review: 'خطر الصوديوم',
  variety: 'الصنف', variety_parent: 'توافق الصنف مع المحصول',
  stage_risk: 'مخاطر مراحل النمو', planting_window: 'موعد الزراعة',
  complete_daily_series: 'سلسلة يومية تغطي الموسم', supply: 'مصدر المياه وقدرة الضخ',
  root_zone_measurements: 'قياسات منطقة الجذور', governing_soil: 'حدود التربة',
  germination_limit_or_surface: 'ملوحة السطح أو حد الإنبات', germination: 'حد الإنبات',
  yield_curve: 'منحنى الغلة', salinity_zero_reference: 'غلة مرجعية صفرية بسبب الملوحة',
  ecw_ds_m: 'ملوحة مياه الري', boron_mg_l: 'البورون', chloride_mg_l: 'الكلوريد',
  infiltration: 'مخاطر الرشح', infiltration_review: 'مراجعة الرشح',
  drainage: 'الصرف', peak_water: 'عجز يوم الذروة', seasonal_water: 'عجز الحصة الموسمية',
  comparable_economics: 'اكتمال المقارنة المالية', orchard_evidence: 'بيانات البستان',
  orchard_cash_flow: 'التدفقات النقدية للبستان', orchard_year_sequence: 'تسلسل سنوات البستان',
  chill_requirement: 'احتياج الصنف إلى البرودة', currency: 'عملة الحساب',
  rootstock_or_pollination: 'توافق الأصل أو التلقيح', future_climate_or_water_risk: 'مخاطر المناخ أو المياه',
  annual_with_orchard: 'تطبيق نموذج البستان على محصول حولي', multi_cut_season: 'موسم متعدد الحشات',
  compare_orchard_npv_separately: 'المقارنة المالية للبستان مستقلة', zero_season_et: 'بخر نتح موسمي صفري',
};

function explain(key: string) {
  if (key.startsWith('zone:')) return `منطقة ${key.slice(5)}`;
  return Object.prototype.hasOwnProperty.call(reasons, key) ? reasons[key] : key;
}

function caseName(row: PlantingComparisonRow) {
  return [row.name_ar || row.crop, row.variety_id].filter(Boolean).join(' · ');
}

const evidenceStatus = {
  AVAILABLE: 'متاح', UNKNOWN: 'غير معروف', CONFLICT: 'متعارض', BLOCKED: 'محجوب',
};

const irrigationTypes: Record<string, string> = {
  drip: 'تنقيط', pivot: 'محوري', flood: 'غمر', sprinkler: 'رش', subsurface: 'تحت السطح', rainfed: 'بعلي',
};

const surfaceBasis: Record<string, string> = {
  complete: 'عينة سطحية مكتملة', missing: 'عينة غير متوفرة', old: 'عينة قديمة', conflicting: 'عينات متعارضة',
  unverified: 'عينة غير موثّقة', other_extract: 'طريقة استخلاص مختلفة', critical_layer: 'طبقة حرجة تتطلب مراجعة',
  zone_only: 'العينة تخص منطقة واحدة', missing_sample_or_date: 'معرّف العينة أو تاريخ أخذها مفقود',
};

function evidenceLabel(labels: Record<string, string>, code?: string | null) {
  return code ? Object.prototype.hasOwnProperty.call(labels, code) ? labels[code] : code : '—';
}

function FieldEvidence({ evidence }: { evidence: PlantingFieldEvidence }) {
  const { surface, water } = evidence;
  return (
    <section className="space-y-1 rounded-lg bg-slate-900 p-2" aria-label="مصادر الحقل والموسم">
      <p>الحقل <bdi>{evidence.field_id}</bdi> · الموسم <bdi>{evidence.season_id}</bdi></p>
      <p>المساحة المسجّلة {fmtNum(evidence.area_ha, 2)} هكتار</p>
      <p>تاريخ الزراعة المسجّل <bdi>{evidence.sowing_date ?? '—'}</bdi> · نهاية الموسم <bdi>{evidence.season_end ?? '—'}</bdi></p>
      <p>طريقة الري المسجّلة · {evidenceLabel(irrigationTypes, evidence.irrigation_type)}</p>
      <p>تحليل ملوحة السطح · {evidenceStatus[surface.status]} · {evidenceLabel(surfaceBasis, surface.basis)}
        {surface.status === 'AVAILABLE' && <> · ECe {fmtNum(surface.value, 2)} dS/m</>}</p>
      {surface.test_id && <p className="break-words">تحليل سابق بعمق غير موثّق · <bdi>{surface.test_id}</bdi> · <bdi>{surface.sampled_on ?? '—'}</bdi></p>}
      {surface.result_id && <p className="break-words">
        عينة التربة · <bdi>{surface.result_id}</bdi> · <bdi>{surface.sampled_on ?? '—'}</bdi>
        {surface.depth_from_cm != null && surface.depth_to_cm != null &&
          <> · عمق <bdi>{surface.depth_from_cm}–{surface.depth_to_cm}</bdi> سم</>}
      </p>}
      {water && <p>تحليل الماء · {evidenceStatus[water.status]}</p>}
      {!!water?.samples?.length && <details>
        <summary className="cursor-pointer">مصادر الماء وعينات التحليل</summary>
        {water.samples.map(sample => <p key={sample.water_source_id} className="break-words">
          المصدر <bdi>{sample.water_source_id}</bdi> · العينة <bdi>{sample.water_quality_sample_id ?? '—'}</bdi>
          {' · '}<bdi>{sample.sampled_at ?? '—'}</bdi>
          {sample.status === 'blocked' && ' · التحليل يحتاج مراجعة قبل اعتماد المصدر'}
        </p>)}
      </details>}
      {water?.status === 'AVAILABLE' && <>
        <p>ملوحة الماء ECw {fmtNum(water.values?.ecw_ds_m, 2)} dS/m</p>
        <p>نسبة امتزاز الصوديوم SAR {fmtNum(water.values?.sar, 2)}</p>
        <p>البورون {fmtNum(water.values?.boron_mg_l, 2)} ملغم/لتر</p>
        <p>الكلوريد {fmtNum(water.values?.chloride_mg_l, 2)} ملغم/لتر</p>
      </>}
    </section>
  );
}

function Comparison({ data, currency }: { data: CropSuitabilityResponse; currency?: string }) {
  const [index, select] = useState(0);
  const rows = data.comparison ?? [];
  if (!data.display_only || data.decision !== 'HOLD' || !rows.length) {
    return <p role="status">لا توجد مقارنة استشارية متاحة لهذا الطلب.</p>;
  }
  const active = rows[index] ?? rows[0];
  const zones = active.zones ?? (rows.length === 1 ? data.zones : undefined);
  const order = (data.comparison_order ?? []).filter(i => rows[i]);
  const { water, economics, orchard } = active;
  return (
    <div className="mt-3 flex flex-col gap-2">
      <strong className="text-amber-200">محاكاة للمراجعة فقط. قرار الزراعة معلّق.</strong>
      {data.field_evidence && <FieldEvidence evidence={data.field_evidence} />}
      {data.source_ref && <p>المصدر المدخل · <bdi>{data.source_ref}</bdi></p>}
      {data.goal && <p>هدف المقارنة · {goals[data.goal]}</p>}
      {data.mix && <div>
        <p>توزيع افتراضي للمساحة على {data.mix.blocks} أجزاء متساوية</p>
        {data.mix.case_ha.map((area, i) => rows[i] && area > 0 &&
          <p key={i}>{caseName(rows[i])} · {fmtNum(area, 2)} هكتار</p>)}
        <p>المتبقي {fmtNum(data.mix.unplanted_ha, 2)} هكتار · الماء {fmtNum(data.mix.gross_m3, 1)} م³ · الهامش {fmtNum(data.mix.margin, 2)} {data.mix.currency}</p>
      </div>}
      {order.length > 0 && (
        <p>ترتيب الحالات المشروطة حسب الهدف · {order.map(i => caseName(rows[i])).join('، ')}</p>
      )}
      <div className="flex flex-wrap gap-2">
        {rows.map((row, i) => (
          <button type="button" key={i} onClick={() => select(i)} aria-pressed={row === active}
            className="rounded-lg border px-3 py-2 aria-pressed:bg-slate-700 focus-visible:outline"
            style={{ color: plantingStatus[row.status]?.[1] }}>
            <bdi>{caseName(row)}</bdi> · {plantingStatus[row.status]?.[0] ?? 'غير محدّد'}
          </button>
        ))}
      </div>
      <div aria-live="polite" className="space-y-1">
        {active.soil_reason_ar && <p>التربة · {active.soil_reason_ar}</p>}
        {!!active.conflicts?.length && <p>تعارض · {active.conflicts.map(explain).join('، ')}</p>}
        {!!active.limits?.length && <p>موانع · {active.limits.map(explain).join('، ')}</p>}
        {!!active.missing?.length && <p>يلزم التحقّق من · {active.missing.map(explain).join('، ')}</p>}
        {(active.germination_max_ds_m != null || active.yield_onset_ds_m != null || active.governing_max_ds_m != null) && (
          <details>
            <summary className="cursor-pointer">حدود ملوحة التربة ECe بوحدة dS/m</summary>
            <p>حد الإنبات {fmtNum(active.germination_max_ds_m, 2)}</p>
            <p>بداية تراجع الغلة {fmtNum(active.yield_onset_ds_m, 2)}</p>
            <p>حد الجذور {fmtNum(active.governing_max_ds_m, 2)}</p>
            {active.relative_yield_salinity_only_pct != null &&
              <p>الغلة النسبية بحسب الملوحة وحدها {fmtNum(active.relative_yield_salinity_only_pct, 2)}٪. لا تتنبأ بإنتاج الحقل.</p>}
            {active.card_source && <p><bdi>{active.card_source}</bdi></p>}
          </details>
        )}
        {water && (
          <>
            <p>احتياج الموسم {fmtNum(water.gross_m3, 1)} م³ · ذروة اليوم {fmtNum(water.peak_m3, 1)} م³</p>
            <p>عجز الذروة {fmtNum(water.peak_deficit_m3, 1)} م³ · عجز الموسم {fmtNum(water.seasonal_deficit_m3, 1)} م³</p>
            <p>المساحة الممكنة مائياً {fmtNum(water.feasible_ha, 2)} هكتار</p>
            {water.unserved_m3 != null && <p>الاحتياج غير المغطّى {fmtNum(water.unserved_m3, 1)} م³</p>}
            {water.monthly_m3 && (
              <details>
                <summary className="cursor-pointer">الاحتياج الشهري</summary>
                {Object.entries(water.monthly_m3).map(([month, volume]) => (
                  <p key={month}><bdi>{month}</bdi> · {fmtNum(volume, 1)} م³</p>
                ))}
              </details>
            )}
          </>
        )}
        {economics && (
          <p>الهامش المفترض {fmtNum(economics.margin, 2)} {economics.currency} · العائد {fmtNum(economics.return_per_m3, 2)} {economics.currency}/م³</p>
        )}
        {orchard && (
          <>
            {currency && orchard.npv != null && <p>صافي القيمة الحالية {fmtNum(orchard.npv, 2)} {currency}</p>}
            <p>سنوات استرداد التكلفة بالخصم · {fmtNum(orchard.discounted_payback_years)}</p>
            {!!orchard.risk_years?.length && <p>سنوات المخاطر · {orchard.risk_years.join('، ')}</p>}
          </>
        )}
      </div>
      {!!zones?.length && <PlantingZoneMap key={index} zones={zones} />}
      {data.note_ar && <p>{data.note_ar}</p>}
    </div>
  );
}

interface PanelProps {
  fieldId?: string | null;
  seasonId?: string | null;
  expectedAuthScope?: string | null;
}

type Result = 'loading' | 'error' | { data: CropSuitabilityResponse; currency?: string };

/** A change of field, season or account discards the draft, opt-in and response together. */
export default function PlantingScenarioPanel({ fieldId, seasonId, expectedAuthScope }: PanelProps) {
  const context = fieldId?.trim() && seasonId?.trim() && expectedAuthScope?.trim()
    ? { fieldId, seasonId, expectedAuthScope } : undefined;
  return <ScenarioEditor key={JSON.stringify([expectedAuthScope, fieldId, seasonId])} context={context} />;
}

function ScenarioEditor({ context }: { context?: PlantingContext }) {
  const [advanced, setAdvanced] = useState(false);
  const [optedIn, setOptedIn] = useState(false);
  const [text, setText] = useState('');
  const [result, setResult] = useState<Result | null>(null);
  const [invalid, setInvalid] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  function clear() {
    active.current?.abort();
    active.current = null;
    setResult(null);
    setInvalid(false);
  }

  async function submit(input: CropSuitabilityInput) {
    clear();
    const controller = new AbortController();
    active.current = controller;
    setResult('loading');
    try {
      const data = await comparePlanting(input, controller.signal, !advanced && optedIn ? context : undefined);
      const currency = input.scenario?.currency;
      if (!controller.signal.aborted) setResult({ data, currency: typeof currency === 'string' ? currency : undefined });
    } catch {
      if (!controller.signal.aborted) setResult('error');
    }
  }

  function compare() {
    try {
      const value = JSON.parse(text);
      if (!Number.isFinite(value?.ph) || !Number.isFinite(value?.ec_dsm) || 'crops' in value || 'owner_scope' in value
        || !Array.isArray(value.scenario?.cases) || !value.scenario.cases.length
        || !Array.isArray(value.scenario?.days) || !value.scenario.days.length) {
        setInvalid(true);
        return;
      }
      void submit(value);
    } catch {
      setInvalid(true);
    }
  }
  return (
    <details className="rounded-xl border border-slate-700 bg-slate-950 p-3 text-xs text-slate-100" dir="rtl">
      <summary className="cursor-pointer font-bold">مقارنة سيناريوهات الزراعة</summary>
      <p className="my-2">بيانات المقارنة مستقلة عن قياسات النموذج السريع.</p>
      <button type="button" className="mb-3 rounded-lg border px-3 py-2"
        onClick={() => { clear(); setOptedIn(false); setAdvanced(!advanced); }}>
        {advanced ? 'العودة إلى النموذج' : 'إدخال متقدّم بصيغة JSON'}
      </button>
      <div hidden={advanced}>
        {context && (
          <div className="mb-3 rounded-lg bg-slate-900 p-2">
            <label>
              <input type="checkbox" checked={optedIn} onChange={event => {
                clear();
                setOptedIn(event.target.checked);
              }} /> استخدام تحاليل الحقل المعتمدة عند المقارنة
            </label>
            <span className="mt-1 block">الحقل <bdi>{context.fieldId}</bdi> · الموسم <bdi>{context.seasonId}</bdi></span>
            <span className="mt-1 block">يتحقق الخادم من المساحة والتواريخ وطريقة الري. يقرأ ملوحة السطح، ويضيف تحليل الماء عند الري. أدخل قياسات الجذور وحدود المحصول بنفسك.</span>
          </div>
        )}
        <PlantingScenarioForm onCompare={submit} onEdit={clear} busy={result === 'loading'} useFieldEvidence={optedIn} />
      </div>
      {advanced && <>
        <p className="my-2">ألصق طلب المقارنة كاملاً مع ph وec_dsm لملوحة عجينة التربة المشبعة بوحدة dS/m، وحالة الري irrigated وبيانات scenario.</p>
        <p className="mb-2">تُحدّد المحاصيل داخل cases والأيام داخل days. يمكن إضافة مناطق zones بمضلّعات محلية غير متداخلة.</p>
        <textarea dir="ltr" rows={4} className="w-full rounded-lg bg-slate-900 p-2 font-mono"
          aria-label="طلب المقارنة بصيغة JSON" value={text}
          onChange={event => { setText(event.target.value); clear(); }} />
        <button type="button" className="my-2 rounded-lg border px-3 py-2 disabled:opacity-50"
          disabled={!text.trim() || result === 'loading'} onClick={compare}>قارن الحالات</button>
        {invalid && <p role="status">راجع JSON والحالات والأيام. احذف crops وowner_scope من المستوى الأعلى للطلب.</p>}
      </>}
      {result === 'loading' && <p role="status">جارٍ إعداد المقارنة…</p>}
      {result === 'error' && <p role="status">تعذّرت المقارنة. راجع القياسات والتواريخ وصلاحية الوصول إلى الحقل والموسم.</p>}
      {result && typeof result === 'object' && <Comparison data={result.data} currency={result.currency} />}
    </details>
  );
}
