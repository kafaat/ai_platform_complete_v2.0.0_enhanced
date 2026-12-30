import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { canAccess } from '../lib/permissions';
import { typedNumber } from '../lib/typedNumber';
import { compareEconomicScenarios, EconomicAccessDenied, type Input, type EconomicComparison } from '../services/api/economicScenarios';

const labels = {
  expected_yield_t_ha: 'الغلة (طن/هـ)',
  crop_price_per_t: 'سعر الطن',
  irrigation_m3_ha: 'الري (م³/هـ)',
  water_price_per_m3: 'سعر م³ الماء',
  energy_kwh_ha: 'الطاقة (ك.و.س/هـ)',
  energy_price_per_kwh: 'سعر ك.و.س',
  fertilizer_kg_ha: 'السماد (كجم/هـ)',
  fertilizer_price_per_kg: 'سعر كجم السماد',
};
const fields = Object.entries(labels);
const sides = ['الأساس', 'البديل'];

function scenario(data: FormData, side: string): Input {
  return Object.fromEntries(fields.map(([key, name]) => {
    const value = typedNumber(name, String(data.get(side + key) ?? ''));
    if (value !== null && value < 0) throw new Error(`تحقق من ${name} في ${side}. يجب ألا يكون سالباً.`);
    return [key, value];
  }));
}

function CompareForm({authScope}: {authScope: string}) {
  const [error, setError] = useState('');
  const quote = useMutation({
    retry: false,
    mutationFn: async (payload: EconomicComparison) => {
      const data = await compareEconomicScenarios(payload, authScope);
      const alt = data.alternatives[0];
      const submitted = [payload.baseline, payload.alternatives[0]];
      const missing = [data.baseline, alt].flatMap((item, i) => fields
        .filter(([key]) => submitted[i][key] === null || item.limitations?.includes(`${key}_missing`))
        .map(([,label]) => `${sides[i]} · ${label}`));
      if (data.status === 'not_evaluated' && !alt.comparable) return {missing, delta: null, currency: payload.currency};
      if (data.status !== 'evaluated' || alt.comparable !== true || missing.length ||
          alt.status !== 'evaluated' || data.baseline.status !== 'evaluated' ||
          !Number.isFinite(alt.margin_delta)) throw new Error('incomplete');
      return {missing, delta: Number(alt.margin_delta), currency: payload.currency};
    },
  });

  return (
    <form className="space-y-3 mt-3 text-sm"
      onChange={() => { quote.reset(); setError(''); }}
      onSubmit={e => {
        e.preventDefault();
        if (quote.isPending) return;
        const input = new FormData(e.currentTarget);
        try {
          const currency = String(input.get('currency') ?? '').trim().toUpperCase();
          if (!/^[A-Z]{3}$/.test(currency)) throw new Error('حدّد رمزاً واحداً للعملة من ثلاثة أحرف لاتينية.');
          quote.mutate({currency, baseline: scenario(input, sides[0]), alternatives: [scenario(input, sides[1])]});
        } catch (err) {
          setError(err instanceof Error ? err.message : 'تحقّق من القيم.');
        }
      }}>
      <p>محاكاة مستقلة للهكتار خلال موسم واحد بالعملة نفسها. لا تُسجّل في الدفتر المالي. اترك المجهول فارغاً وأدخل الصفر إن كان مقيساً.</p>
      <label>رمز العملة <input required name="currency" placeholder="YER" maxLength={3} className="w-24 rounded bg-sahool-surface-2 p-1"/></label>
      <div className="grid grid-cols-2 gap-3">
        {sides.map(side => <fieldset key={side} className="space-y-2 min-w-0">
          <legend>{side}</legend>
          {fields.map(([key,name]) => <label className="block" key={key}>{name}
            <input className="block w-full rounded bg-sahool-surface-2 p-1" name={side+key} aria-label={`${side} · ${name}`} inputMode="decimal" />
          </label>)}
        </fieldset>)}
      </div>
      <button className="rounded p-2 bg-emerald-700 text-white" disabled={quote.isPending} type="submit">
        {quote.isPending ? 'جارٍ الحساب…' : 'احسب فرق الهامش'}
      </button>
      {error && <p role="alert">{error}</p>}
      {quote.isError && <p role="alert">{quote.error instanceof EconomicAccessDenied
        ? 'لا تملك صلاحية مقارنة السيناريوهات الاقتصادية.'
        : 'تعذّر التحقق من نتيجة المقارنة. راجع البيانات.'}</p>}
      {quote.data && <p role="status">{quote.data.delta === null
        ? `لم تُقيّم المقارنة. المدخلات الناقصة · ${quote.data.missing.join('، ')}`
        : `فرق هامش البديل عن الأساس · ${quote.data.delta} ${quote.data.currency} لكل هكتار`}</p>}
    </form>
  );
}

export default function EconomicScenarioPanel() {
  const identity = useAuthSessionQueryIdentity();
  const [open, setOpen] = useState(false);
  const role = identity?.[2] ?? undefined;
  if (!identity || !canAccess(role, 'scenario-compare') || !canAccess(role, 'economics')) return null;
  return (
    <section className="rounded-lg border border-slate-700 p-4">
      <button className="font-semibold" aria-expanded={open} onClick={() => setOpen(!open)} type="button">
        مقارنة اقتصادية مستقلة
      </button>
      {open && <CompareForm key={JSON.stringify(identity)} authScope={JSON.stringify([identity[0], String(identity[1])])} />}
    </section>
  );
}
