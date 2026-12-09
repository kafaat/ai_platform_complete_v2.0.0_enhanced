import { useState } from 'react';
import { useAuthQueryIdentity } from '../../hooks/useAuth';
import { useCropCardsIndex } from '../../hooks/useApi';
import { getAuthScope } from '../../lib/authStorage';
import FertilizerQuoteCard from './FertilizerQuoteCard';
import { useNutrient4rPlan } from '../../hooks/useWaterFieldOps';
import {
  acceptedFertilizerEstimate, buildFertilizerScenario,
  type FertilizerScenarioForm, type FertilizerScenarioInput,
} from '../../lib/fertilizerScenario';
import { fmtNum } from '../../lib/waterFieldOps';
import { T } from '../ds';

const numericFields = [
  ['target_yield_t_ha', 'الغلة المستهدفة (طن/هكتار)'],
  ['uptake_kg_per_t', 'امتصاص المغذي (كغ/طن)'],
  ['soil_supply_kg_ha', 'إمداد التربة (كغ/هكتار)'],
  ['fertilizer_grade_pct', 'تركيز المغذي في المنتج (%)'],
  ['use_efficiency', 'كفاءة الاستخدام (0.1–1)'],
] as const;

function ScenarioForm({ authScope }: { authScope: string | null }) {
  const [form, setForm] = useState<FertilizerScenarioForm>({
    input_basis: 'synthetic', nutrient_basis: 'N', source_ref: '',
    target_yield_t_ha: '', uptake_kg_per_t: '', soil_supply_kg_ha: '',
    fertilizer_grade_pct: '', use_efficiency: '',
  });
  const [submitted, setSubmitted] = useState<FertilizerScenarioInput | null>(null);
  const update = <K extends keyof FertilizerScenarioForm>(key: K, value: FertilizerScenarioForm[K]) => {
    setSubmitted(null);
    setForm(previous => ({ ...previous, [key]: value }));
  };
  // Select an authoritative crop ID, not an independently guessed alias.
  // Manual planning remains available without the crop-card index.
  const cropIndex = useCropCardsIndex(Boolean(form.district_id?.trim() || form.crop));
  const crops = Array.isArray(cropIndex.data?.crops) ? cropIndex.data.crops : [];
  const catalogReady = !cropIndex.isLoading && !cropIndex.isFetching && !cropIndex.isError && !cropIndex.isPlaceholderData;
  const proposed = buildFertilizerScenario(form);
  const selectedCrop = proposed?.district?.crop;
  const candidate = proposed && (!proposed.district ||
    (catalogReady && crops.some(c => c.crop_id === selectedCrop))) ? proposed : null;
  // Separate from the approved field-sample query. This request never carries a field ID.
  const query = useNutrient4rPlan(submitted ? { fertilizer_scenario: submitted } : null, null);
  const queryPending = query.isLoading || query.isFetching || query.isPlaceholderData;
  const estimate = submitted && !query.isError && !queryPending
    ? acceptedFertilizerEstimate(query.data?.fertilizer_scenario, submitted) : null;
  const calibration = estimate ? query.data?.fertilizer_scenario?.district_calibration : undefined;
  return (
    <section aria-label="محاكاة كمية السماد" className="flex flex-col gap-2 rounded-lg border p-2" style={{ borderColor: T.line }}>
      <b style={{ color: T.ink }}>محاكاة كمية السماد التجاري (4R)</b>
      <p className="text-[11px]" style={{ color: T.muted }}>
        افتراضات مستقلة عن عينة الحقل المعتمدة. لا تمثل وصفة أو تفويض تنفيذ أو مطابقة محلية.
        أدخل كل القيم على أساس المغذي نفسه؛ مرجع المصدر يُذكر ولا يُتحقق منه هنا.
      </p>
      <label>أساس المدخلات
        <select value={form.input_basis} onChange={e => update('input_basis', e.target.value === 'synthetic' ? 'synthetic' : 'operator_supplied')}>
          <option value="synthetic">اصطناعية</option>
          <option value="operator_supplied">مدخلات المشغّل</option>
        </select>
      </label>
      <label>أساس المغذي
        <select value={form.nutrient_basis} onChange={e => update('nutrient_basis', e.target.value as FertilizerScenarioForm['nutrient_basis'])}>
          <option value="N">N</option><option value="P2O5">P₂O₅</option><option value="K2O">K₂O</option>
        </select>
      </label>
      <label>مرجع الافتراضات
        <input value={form.source_ref} maxLength={500} onChange={e => update('source_ref', e.target.value)} />
      </label>
      <p className="text-xs">معايرة إقليمية اختيارية: اترك الحقول الثلاثة فارغة للحساب اليدوي، أو أدخل معرف المديرية واختر بطاقة المحصول وأدخل الصنف إن عُرف. لا تعني المعايرة اعتماد المطابقة.</p>
      <label>معرف المديرية (اختياري)
        <input value={form.district_id ?? ''} maxLength={100} onChange={e => update('district_id', e.target.value)} />
      </label>
      <label>المحصول للمعايرة
        <select value={form.crop ?? ''} disabled={!catalogReady}
          onChange={e => update('crop', e.target.value)}>
          <option value="">اختر بطاقة المحصول</option>
          {crops.map(c => <option key={c.crop_id} value={c.crop_id}>
            {[c.name_ar, c.name_en, c.crop_id].filter(Boolean).join(' / ')}
          </option>)}
        </select>
      </label>
      {form.district_id?.trim() && cropIndex.isError && <p role="alert">تعذر قراءة بطاقات المحاصيل؛ لا يمكن إرسال معايرة إقليمية.</p>}
      <label>الصنف للمعايرة (اختياري)
        <input value={form.cultivar ?? ''} maxLength={100} onChange={e => update('cultivar', e.target.value)} />
      </label>
      {numericFields.map(([key, label]) => (
        <label key={key}>{label}
          <input type="number" step="any" value={form[key]} onChange={e => update(key, e.target.value)} />
        </label>
      ))}
      <button type="button" disabled={!candidate || query.isFetching}
        onClick={() => { if (candidate) setSubmitted(candidate); }}>
        احسب التقدير على الخادم
      </button>
      {submitted && queryPending && !query.isError && <p role="status">جارٍ الحساب أو تحديثه…</p>}
      {submitted && query.isError && <p role="alert">تعذّر الحساب على الخادم. لا يوجد تقدير معتمد.</p>}
      {submitted && !queryPending && !query.isError && !estimate && (
        <p role="status">لم يُعد الخادم تقديرًا مطابقًا للمدخلات مع حدود الاعتماد المطلوبة.</p>
      )}
      {estimate && submitted && (
        <dl aria-label="تقدير الخادم" className="grid grid-cols-2 gap-1">
          <dt>المغذي المطلوب ({submitted.nutrient_basis}، كغ/هكتار)</dt>
          <dd>{fmtNum(estimate.nutrient_to_apply_kg_ha, 2)}</dd>
          <dt>السماد التجاري (كغ/هكتار)</dt>
          <dd>{fmtNum(estimate.product_kg_ha, 2)}</dd>
          <dt>مرجع الافتراضات (غير متحقق)</dt><dd>{submitted.source_ref}</dd>
        </dl>
      )}
      {calibration && (
        <dl aria-label="دليل المعايرة الإقليمية">
          <dt>المديرية والمحصول</dt><dd>{calibration.district_id} / {calibration.crop}</dd>
          <dt>حالة المعايرة</dt><dd>{calibration.locally_calibrated ? 'معايرة مرجعية متحقق منها في الكتالوج' : 'مرجع أساسي دون معايرة محلية'}</dd>
          <dt>الطبقة</dt><dd>{calibration.tier}</dd>
          <dt>معامل الطلب الموسمي</dt><dd>{fmtNum(calibration.seasonal_demand_factor, 3)}</dd>
          <dt>مراجع المعايرة</dt><dd>{calibration.sources.join('؛ ') || 'غير متاحة'}</dd>
        </dl>
      )}
      {estimate && submitted && authScope && <FertilizerQuoteCard key={JSON.stringify([submitted, calibration, estimate])} planning={submitted} estimate={estimate} calibration={calibration} authScope={authScope} />}
    </section>
  );
}

export default function FertilizerScenarioCard() {
  const identity = useAuthQueryIdentity();
  const [tenantId] = identity;
  // A tenant, account or role change clears assumptions, estimates and quotes.
  return tenantId ? <ScenarioForm key={JSON.stringify(identity)} authScope={getAuthScope()} /> : null;
}
