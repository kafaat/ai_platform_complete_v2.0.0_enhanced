import { useState, type FormEvent } from 'react';
import type { CropSuitabilityInput } from '../../hooks/useCropPropagation';

// Both grain cards use the same 15 + 25 + 50 + 30 day Kc profile.
const seasonDays = 120;
const dayMs = 86_400_000;
const grains = [
  { crop: 'wheat', label: 'القمح', forCrop: 'للقمح', varieties: [['wheat_aziz', 'عزيز'], ['wheat_local_highland', 'محلّي للمرتفعات']] },
  { crop: 'barley', label: 'الشعير', forCrop: 'للشعير', varieties: [['barley_bakkur', 'بكّور']] },
];

const grid = 'grid grid-cols-2 gap-2';
const control = 'mt-1 block w-full min-w-0 rounded-lg border border-slate-600 bg-slate-900 p-2';
const section = 'min-w-0 space-y-2 border-t border-slate-700 pt-2';

function Measure({ name, label, min = 0, max, optional = false }: {
  name: string; label: string; min?: number | null; max?: number; optional?: boolean;
}) {
  return (
    <label className="min-w-0">{label}{!optional && ' *'}
      <input className={control} name={name} type="number" dir="ltr" step="any"
        min={min ?? undefined} max={max} required={!optional} />
    </label>
  );
}

interface Props {
  onCompare: (request: CropSuitabilityInput) => void;
  onEdit: () => void;
  busy: boolean;
  useFieldEvidence: boolean;
}

export default function PlantingScenarioForm({ onCompare, onEdit, busy, useFieldEvidence }: Props) {
  const [start, setStart] = useState('');
  const [irrigated, setIrrigated] = useState(false);
  const [goal, setGoal] = useState('water');
  const financial = goal !== 'water';
  const [error, setError] = useState('');
  // ISO calendar dates only. Avoid timezone and daylight-saving shifts at midnight.
  const startTime = Date.parse(start);
  const end = start.length === 10 && Number.isFinite(startTime)
    ? new Date(startTime + (seasonDays - 1) * dayMs).toISOString().slice(0, 10)
    : undefined;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    if (!form.reportValidity()) return;
    const fields = new FormData(form);
    const text = (name: string) => String(fields.get(name) ?? '').trim();
    const number = (name: string) => Number(text(name));
    const optional = (name: string) => text(name) ? number(name) : undefined;

    if (!text('source_ref')) return setError('أدخل مصدر البيانات والافتراضات.');
    if (number('area_ha') <= 0) return setError('يجب أن تكون المساحة أكبر من صفر.');
    if (number('initial_store_mm') > number('storage_mm')) return setError('المخزون الأولي يتجاوز سعة التخزين.');
    if (number('leaching_pct') >= 100) return setError('يجب أن تكون نسبة الغسيل أقل من 100٪.');

    const outage = irrigated && text('outage') ? (Date.parse(text('outage')) - startTime) / dayMs : null;
    if (!end || (outage != null && (!Number.isInteger(outage) || outage < 0 || outage >= seasonDays))) {
      return setError('راجع تاريخ الزراعة ويوم توقف الضخ ضمن الموسم.');
    }
    const weather = { et0_mm: number('et0_mm'), effective_rain_mm: number('effective_rain_mm') };
    const days = Array.from({ length: seasonDays }, (_, index) => ({
      ...weather,
      ...(index === outage && { pumping_hours: 0 }),
    }));
    const cases = grains.map(({ crop }) => ({
      crop,
      variety_id: text(crop + '_variety') || undefined,
      risk_review: text(crop + '_risk'),
      ...(irrigated && {
        max_ecw_ds_m: optional(crop + '_ecw'),
        max_boron_mg_l: optional(crop + '_boron'),
        max_chloride_mg_l: optional(crop + '_chloride'),
      }),
      ...(financial && {
        sales_per_ha: number(crop + '_sales'),
        costs_per_ha: number(crop + '_costs'),
      }),
    }));

    onCompare({
      ph: number('ph'), ec_dsm: number('ec_dsm'), temp_mean_c: number('temp_mean_c'), irrigated,
      scenario: {
        source_ref: text('source_ref'), start_date: start, area_ha: number('area_ha'),
        initial_store_mm: number('initial_store_mm'), storage_mm: number('storage_mm'),
        root_zone_confirmed: fields.has('root_zone_confirmed'),
        drainage_verified: text('drainage') ? text('drainage') === 'yes' : undefined,
        ...(!useFieldEvidence && { surface_ece_ds_m: optional('surface_ece_ds_m') }),
        leaching_fraction: number('leaching_pct') / 100,
        ...(irrigated && { supply: {
          flow_m3_h: number('flow_m3_h'), network_m3_h: number('network_m3_h'),
          hours_per_day: number('hours_per_day'), seasonal_m3: number('seasonal_m3'),
          efficiency: number('efficiency_pct') / 100,
          ...(!useFieldEvidence && {
            ecw_ds_m: optional('ecw_ds_m'), sar: optional('sar'),
            boron_mg_l: optional('boron_mg_l'), chloride_mg_l: optional('chloride_mg_l'),
          }),
        } }),
        ...(financial && {
          currency: text('currency').toUpperCase(),
          ...(irrigated && { energy_per_m3: number('energy_per_m3') }),
        }),
        cases, days, goal: text('goal'),
      },
    });
  }

  return (
    <form className="space-y-4" onSubmit={submit}
      onChange={() => { onEdit(); setError(''); }}>
      <p>نقارن القمح والشعير على كامل المساحة لكل منهما. الحقول ذات النجمة مطلوبة. اترك البيانات الاختيارية المجهولة فارغة. يبقى القرار للمراجعة.</p>
      <fieldset className={section}>
        <legend className="font-bold">الحقل والموسم</legend>
        <label className="block">مصدر البيانات والافتراضات *
          <input className={control} name="source_ref" required maxLength={160} />
        </label>
        <div className={grid}>
          <Measure name="area_ha" label="مساحة الحقل (هكتار)" />
          <label>تاريخ الزراعة *
            <input className={control} type="date" name="start_date" required dir="ltr"
              min="1900-01-01" max="2200-12-31" value={start} onChange={event => setStart(event.target.value)} />
          </label>
          <label>طريقة الري *
            <select className={control} name="irrigation" required onChange={event => {
              setIrrigated(event.target.value === 'irrigated');
              if (goal === 'return_per_m3') setGoal('water');
            }}>
              <option value="">اختر</option>
              <option value="rainfed">بعلي</option>
              <option value="irrigated">مروي</option>
            </select>
          </label>
          <Measure name="temp_mean_c" label="متوسط الحرارة للموسم (°م)" min={null} />
        </div>
        <p className="text-amber-200">افتراض للمحاكاة فقط. نفترض قيمًا ثابتة للبخر النتح المرجعي والمطر الفعّال يوميًا لمدة {seasonDays} يومًا
          {end && <> حتى <bdi>{end}</bdi></>}. استخدم JSON لسلسلة يومية متغيّرة.</p>
        <div className={grid}>
          <Measure name="et0_mm" label="البخر النتح المرجعي ET0 (مم/يوم)" />
          <Measure name="effective_rain_mm" label="المطر الفعّال (مم/يوم)" />
        </div>
      </fieldset>
      <fieldset className={section}>
        <legend className="font-bold">التربة ومخزون الماء</legend>
        <p>قياسات ECe من مستخلص العجينة المشبعة عند 25°م.</p>
        <div className={grid}>
          <Measure name="ph" label="حموضة التربة pH" max={14} />
          <Measure name="ec_dsm" label="ملوحة التربة ECe (dS/m)" />
          <Measure name="initial_store_mm" label="المخزون الأولي المتاح (مم)" />
          <Measure name="storage_mm" label="سعة التخزين (مم)" />
          <Measure name="leaching_pct" label="نسبة الغسيل (٪)" max={100} />
          {!useFieldEvidence && <Measure name="surface_ece_ds_m" label="ملوحة السطح ECe (dS/m)" optional />}
          <label>كفاية الصرف
            <select className={control} name="drainage">
              <option value="">غير موثّقة</option>
              <option value="yes">موثّق وكافٍ</option>
              <option value="no">غير كافٍ</option>
            </select>
          </label>
        </div>
        <label className="block"><input type="checkbox" name="root_zone_confirmed" /> قياس ملوحة التربة يمثّل منطقة الجذور</label>
      </fieldset>
      {irrigated && <fieldset className={section}>
        <legend className="font-bold">جدول الضخ وتحليل الماء</legend>
        <div className={grid}>
          <Measure name="flow_m3_h" label="تصريف المضخة (م³/ساعة)" />
          <Measure name="network_m3_h" label="قدرة الشبكة (م³/ساعة)" />
          <Measure name="hours_per_day" label="ساعات الضخ يوميًا" max={24} />
          <label>يوم توقف الضخ
            <input className={control} type="date" dir="ltr" name="outage" min={start} max={end} />
          </label>
          <Measure name="seasonal_m3" label="الحصة الموسمية (م³)" />
          <Measure name="efficiency_pct" label="كفاءة الري (20–100٪)" min={20} max={100} />
          {!useFieldEvidence && <>
            <Measure name="ecw_ds_m" label="ملوحة ماء الري ECw (dS/m)" optional />
            <Measure name="sar" label="نسبة امتزاز الصوديوم SAR" optional />
            <Measure name="boron_mg_l" label="البورون في الماء (ملغم/لتر)" optional />
            <Measure name="chloride_mg_l" label="الكلوريد في الماء (ملغم/لتر)" optional />
          </>}
        </div>
      </fieldset>}
      <fieldset className={section}>
        <legend className="font-bold">المقارنة</legend>
        <label className="block">هدف المقارنة *
          <select className={control} name="goal" value={goal} onChange={event => setGoal(event.target.value)}>
            <option value="water">تقليل الاحتياج إلى الماء</option>
            <option value="profit">الهامش الموسمي</option>
            {irrigated && <option value="return_per_m3">العائد لكل متر مكعب</option>}
          </select>
        </label>
        {financial && <div className={grid}>
          <label>رمز العملة (3 أحرف لاتينية) *
            <input className={control} required dir="ltr" name="currency" pattern="[A-Za-z]{3}" maxLength={3} />
          </label>
          {irrigated && <Measure name="energy_per_m3" label="تكلفة الضخ للمتر المكعب" />}
        </div>}
        <p>انقل تقييم مخاطر مراحل النمو{irrigated && ' والحدود القصوى لجودة الماء'} عن المراجع الزراعي لكل محصول.</p>
      </fieldset>
      {grains.map(({ crop, label, forCrop, varieties }) => <fieldset className={section} key={crop}>
        <legend className="font-bold">{label}</legend>
        <div className={grid}>
          <label>صنف {label}
            <select className={control} name={crop + '_variety'}>
              <option value="">غير محدّد</option>
              {varieties.map(([key, name]) => <option key={key} value={key}>{name}</option>)}
            </select>
          </label>
          <label>مخاطر {label}
            <select className={control} name={crop + '_risk'}>
              <option value="unknown">غير معروفة</option>
              <option value="conflict">تعارض</option>
              <option value="blocked">مانع</option>
              <option value="clear">رُوجعت بلا مانع</option>
            </select>
          </label>
          {irrigated && <>
            <Measure name={crop + '_ecw'} label={`حد ملوحة الماء ${forCrop} (dS/m)`} optional />
            <Measure name={crop + '_boron'} label={`حد البورون ${forCrop} (ملغم/لتر)`} optional />
            <Measure name={crop + '_chloride'} label={`حد الكلوريد ${forCrop} (ملغم/لتر)`} optional />
          </>}
          {financial && <>
            <Measure name={crop + '_sales'} label={`مبيعات ${label} للهكتار`} />
            <Measure name={crop + '_costs'} label={`تكاليف ${label} للهكتار دون الضخ`} />
          </>}
        </div>
      </fieldset>)}
      {error && <p className="text-rose-200" role="alert">{error}</p>}
      <button type="submit" className="rounded-lg border px-3 py-2 disabled:opacity-50" disabled={busy}>قارن الحالات</button>
    </form>
  );
}
