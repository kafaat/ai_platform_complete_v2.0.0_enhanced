import type { InteractiveCalculatorInput, InteractiveCalculatorResult } from '../services/api/irrigationEngineeringCalculator';
import type { IrrigationNetworkResult, PumpingTest } from '../services/api/irrigationNetworkCalculator';

type Draft = Record<string, string>;
type SurveyProps = { form: Draft; set: (key: string, value: string) => void };

const drainage = {
  source: 'مرجع مسح الصرف',
  above: 'التوصيل الهيدروليكي فوق منسوب المصرف (م/يوم)',
  below: 'التوصيل الهيدروليكي تحت منسوب المصرف (م/يوم)',
  depth: 'العمق المكافئ للتباعد المدروس (م)',
  head: 'ارتفاع الماء فوق المصرف عند المنتصف (م)',
  recharge: 'التغذية المطلوب صرفها (مم/يوم)',
};

const recipe = {
  source: 'مرجع وصفة التسميد',
  nitrogen: 'كتلة النيتروجين العنصري لكامل المساحة (كجم N)',
  fraction: 'حصة الحقن من حجم الرية (٪)',
  limit: 'حد التركيز في الوصفة (ملجم N/لتر، اختياري)',
};

const pump = {
  source: 'مرجع اختبار الضخ',
  duration: 'مدة الاختبار (دقيقة)',
  static: 'عمق الماء الساكن (م)',
  pumping: 'عمق الماء أثناء الضخ (م)',
  discharge: 'التصرف المقيس (م³/ساعة)',
};

function Survey({ title, note, fields, prefix, form, set }: SurveyProps & {
  title: string; note: string; fields: Draft; prefix: string;
}) {
  return <details className="space-y-2 rounded-lg border border-slate-700 p-3">
    <summary className="cursor-pointer text-sm text-emerald-300">{title}</summary>
    <p className="text-xs text-slate-400">{note}</p>
    {Object.entries(fields).map(([name, label]) => {
      const key = prefix + name;
      return <label key={name} className="block space-y-1 text-xs text-slate-300">{label}
        <input className="block w-full rounded-lg border border-slate-700 bg-slate-950 p-2 text-slate-100"
          {...(name === 'source' ? { type: 'text', maxLength: 512 } : { type: 'number', step: 'any', min: 0 })}
          value={form[key] ?? ''} onChange={event => set(key, event.target.value)} />
      </label>;
    })}
  </details>;
}

function started(form: Draft, prefix: string) {
  return Object.keys(form).some(key => key.startsWith(prefix) && form[key].trim());
}

function read(form: Draft, prefix: string, title: string) {
  const source = form[prefix + 'source']?.trim();
  if (!source) throw new Error('أدخل المرجع في ' + title);
  const number = (name: string, zeroAllowed = false) => {
    const raw = form[prefix + name]?.trim();
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < 0 || (!zeroAllowed && value === 0)) {
      throw new Error('أكمل القياسات وتحقق من قيمها في ' + title);
    }
    return value;
  };
  return { source, number };
}

export function DesignInputs(props: SurveyProps) {
  return <>
    <p className="text-sm text-slate-400">نتائج هذه المدخلات مؤقتة. حفظ مخطط الأصل وإصدار الشهادة إجراءان منفصلان.</p>
    <Survey {...props} title="تصميم تباعد المصارف" fields={drainage} prefix="drain."
      note="تقدير هوخهودت في الحالة المستقرة. أدخل العمق المكافئ من دراسة التباعد، ولا تستبدله بعمق دفن الأنبوب." />
    <Survey {...props} title="التسميد مع الري بالتنقيط" fields={recipe} prefix="recipe."
      note="مقارنة تركيز النيتروجين أثناء الحقن بمتوسط الرية. لا تغيّر كمية الماء ولا تحدد جرعة للتنفيذ." />
  </>;
}

export function designInputs(form: Draft) {
  const inputs: Pick<InteractiveCalculatorInput, 'drainageDesign' | 'fertigationScenario'> = {};
  if (started(form, 'drain.')) {
    const { source, number } = read(form, 'drain.', 'تصميم الصرف');
    inputs.drainageDesign = {
      source_ref: source, k_above_m_day: number('above'), k_below_m_day: number('below'),
      equivalent_depth_m: number('depth'), midpoint_head_m: number('head'), recharge_mm_day: number('recharge'),
    };
  }
  if (started(form, 'recipe.')) {
    const { source, number } = read(form, 'recipe.', 'سيناريو التسميد');
    const fraction = number('fraction') / 100;
    if (fraction <= 0 || fraction > 1) throw new Error('حصة الحقن أكبر من الصفر ولا تتجاوز 100٪.');
    inputs.fertigationScenario = {
      recipe_ref: source, nitrogen_kg: number('nitrogen'), injection_fraction: fraction,
      ...(form['recipe.limit']?.trim() && { max_concentration_mg_l: number('limit') }),
    };
  }
  return inputs;
}

const show = (value: number | null) => typeof value === 'number' && Number.isFinite(value)
  ? value.toLocaleString('ar', { maximumSignificantDigits: 5 }) : '—';

function matches(inputs: object, echo: unknown): boolean {
  return typeof echo === 'object' && echo !== null && Object.entries(inputs).every(
    ([key, value]) => Object.prototype.hasOwnProperty.call(echo, key) && (echo as Record<string, unknown>)[key] === value,
  );
}

function positive(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

export function DesignReports({ form, result }: { form: Draft; result: InteractiveCalculatorResult }) {
  const { drainageDesign, fertigationScenario } = designInputs(form);
  if (!drainageDesign && !fertigationScenario) return null;
  const drain = result.hydraulics.drainage_design;
  const nutrient = result.water_demand.fertigation_scenario;
  const limit = fertigationScenario?.max_concentration_mg_l ?? null;
  const consistent = nutrient?.status === 'not_evaluated'
    ? nutrient.reason === 'no_water_need' || nutrient.reason === 'unsupported_system'
    : nutrient?.status === 'estimated' && form.systemType === 'drip'
      && positive(nutrient.concentration_mg_l) && positive(nutrient.injection_water_m3)
      && positive(nutrient.whole_irrigation_average_mg_l)
      && nutrient.exceeds_declared_limit === (limit === null ? null : nutrient.concentration_mg_l > limit);
  return <div className="grid gap-3 text-sm text-slate-200 md:grid-cols-2">
    {drainageDesign && (drain?.execution_authorized === false && positive(drain.spacing_m) && matches(drainageDesign, drain.inputs)
      ? <section className="rounded-xl border border-slate-700 p-3" aria-label="نتيجة تصميم الصرف">
        <h3 className="font-semibold text-emerald-300">التباعد التقديري بين المصارف</h3>
        <p>{show(drain.spacing_m)} م · {drain.inputs.source_ref}</p>
        <p>يتطلب التصميم مراجعة العمق المكافئ والمخرج قبل التنفيذ.</p>
      </section> : <p role="status">نتيجة تصميم الصرف غير متاحة لهذا المسح.</p>)}
    {fertigationScenario && (consistent && nutrient?.execution_authorized === false && matches(fertigationScenario, nutrient)
      && limit === nutrient.max_concentration_mg_l
      ? <section className="space-y-1 rounded-xl border border-slate-700 p-3" aria-label="تقدير التسميد مع الري">
        <h3 className="font-semibold text-emerald-300">تركيز النيتروجين · {nutrient.recipe_ref}</h3>
        {nutrient.status === 'estimated' ? <>
          <p>أثناء الحقن {show(nutrient.concentration_mg_l)} ملجم/لتر في {show(nutrient.injection_water_m3)} م³</p>
          <p>متوسط الرية {show(nutrient.whole_irrigation_average_mg_l)} ملجم/لتر</p>
          <p>{nutrient.exceeds_declared_limit === true ? 'التركيز يتجاوز حد الوصفة. راجع المهندس الزراعي.'
            : nutrient.exceeds_declared_limit === false ? 'التركيز ضمن الحد المُدخل.' : 'حد الوصفة غير متاح للمقارنة.'}</p>
        </> : <p>{nutrient.reason === 'no_water_need' ? 'لا احتياج للماء. لا تُضف رية لحمل السماد.'
          : 'ينطبق هذا الحساب على التنقيط فقط.'}</p>}
        <p className="text-xs text-amber-300">تقدير غير معتمد. يلزم التحقق من الوصفة والحاقن ومنع الرجوع. لا إذن بالحقن.</p>
      </section> : <p role="status">نتيجة التسميد غير متاحة لهذه الوصفة.</p>)}
  </div>;
}

const slots = [1, 2, 3];
export function WellInputs(props: SurveyProps) {
  return <div className="grid gap-2 md:grid-cols-3">
    {slots.map(i => <Survey key={i} {...props} prefix={'pump' + i + '.'} fields={pump} title={'اختبار ضخ البئر ' + i}
      note="أدخل الأعماق من النقطة المرجعية نفسها. اترك جميع الخانات فارغة للبئر غير المختبرة." />)}
  </div>;
}

export function wellInputs(form: Draft): Array<PumpingTest | undefined> | undefined {
  if (!started(form, 'pump')) return undefined;
  return slots.map(i => {
    const prefix = 'pump' + i + '.';
    if (!started(form, prefix)) return undefined;
    const { source, number } = read(form, prefix, 'اختبار ضخ البئر ' + i);
    const test = {
      source_ref: source, duration_min: number('duration'), static_level_m: number('static', true),
      pumping_level_m: number('pumping'), discharge_m3_h: number('discharge'),
    };
    if (test.pumping_level_m <= test.static_level_m) throw new Error('يجب أن يزداد عمق الماء أثناء الضخ في البئر ' + i);
    return test;
  });
}

export function WellReports({ form, fieldId, result }: { form: Draft; fieldId: string; result: IrrigationNetworkResult }) {
  const tests = wellInputs(form);
  if (!tests) return null;
  const balance = result.reservoir_balance;
  const reports = balance.hourly_scenario?.pumping_tests ?? balance.pumping_tests;
  return <section aria-label="نتائج اختبارات الضخ" className="mt-4 space-y-2 rounded-lg border border-slate-700 p-3 text-sm">
    {slots.map(i => {
      const test = tests[i - 1];
      if (!test) return null;
      const report = reports?.['well:' + fieldId + ':' + i];
      return report?.sustainable_yield_m3_h === null && matches(test, report)
        && positive(report.drawdown_m) && positive(report.specific_capacity_m3_h_per_m)
        ? <p key={i}>البئر {i} · {test.source_ref} · الهبوط {show(report.drawdown_m)} م · السعة النوعية {show(report.specific_capacity_m3_h_per_m)} م³/ساعة لكل متر</p>
        : <p key={i} role="status">نتيجة اختبار البئر {i} غير متاحة.</p>;
    })}
    <p className="text-xs text-amber-300">لا يثبت هذا الاختبار السحب المستدام من الخزان الجوفي ولا يغيّر إمداد الشبكة.</p>
  </section>;
}
