import { useEffect, useMemo, useState } from 'react';
import { RefreshCcw, CheckCircle2, MinusCircle, XCircle } from 'lucide-react';
import { useFarms, useRotationSuggest, usePlantingCheck, useCropOperationsCalendar } from '../../hooks/useApi';
import { candidateKey, farmDateIso, groupRanked, monthOfIso, ratingColor, type RotationCandidate } from '../../lib/plantingAdvisor';
import { plantingFitTone } from '../../lib/yemeniCalendar';
import { T } from '../ds';

interface Props {
  fieldId: string;
  farmId?: string | null;
  /** محصول الحقل الحاليّ — يقود اقتراح الدورة الزراعيّة. */
  cropLabel?: string | null;
  /** تاريخ اليوم ISO (من سياق التقويم) — لملاءمة الشهر؛ غيابه يعطّل الفحص لا يخمّنه. */
  todayIso?: string | null;
  enabled?: boolean;
}

const FIT_COLOR: Record<string, string> = { good: '#86efac', ok: '#fde68a', bad: '#fca5a5', unknown: '#64748b' };

/** «ماذا أزرع بعد محصولي؟»: اقتراح الدورة الزراعيّة (good/acceptable/avoid بأسباب
 *  يمنيّة من جدول الدورة) + ملاءمة الشهر الحاليّ للمرشَّح المُختار — الأحكام كلّها
 *  من الخادم، وdisclaimer «توجّه لا تفرض» يُعرَض. */
export default function PlantingAdvisorCard(props: Props) {
  if (props.enabled === false || !props.cropLabel) return null;
  return <Advisor key={JSON.stringify([props.fieldId, props.cropLabel])} {...props} />;
}

function Advisor({ cropLabel, todayIso, farmId, enabled = true }: Props) {
  const farms = useFarms(!!farmId && todayIso === undefined);
  const zone = farmId && !farms.isError && !farms.isPlaceholderData
    ? farms.data?.find(farm => farm.farm_id === farmId)?.timezone : null;
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    if (!zone) return;
    const timer = window.setInterval(() => setNow(new Date()), 30_000);
    return () => window.clearInterval(timer);
  }, [zone]);
  const today = todayIso === undefined ? farmDateIso(zone, now) : todayIso;
  const [proposed, setProposed] = useState<string | null>(null);
  const date = proposed ?? today;
  const month = monthOfIso(date);
  const suggestQ = useRotationSuggest(cropLabel, enabled);
  const response = suggestQ.isError || suggestQ.isPlaceholderData ? undefined : suggestQ.data;
  const groups = useMemo(() => groupRanked(response), [response]);
  const [pickedId, setPickedId] = useState<string | null>(null);
  const choices = [...groups.good, ...groups.acceptable, ...groups.avoid];
  const picked = choices.find(c => candidateKey(c) === pickedId);
  const candidate = picked ? candidateKey(picked) : null;
  const checkQ = usePlantingCheck(candidate, month);
  const operationsQ = useCropOperationsCalendar(candidate ?? response?.previous_crop_id ?? cropLabel, enabled);
  const operations = operationsQ.isError || operationsQ.isPlaceholderData ? undefined : operationsQ.data;
  const operationStages = operations?.stages ?? operations?.calendar ?? [];
  const fit = checkQ.isError || checkQ.isPlaceholderData ? undefined : checkQ.data;
  const fitTone = plantingFitTone(fit);

  const pill = (c: RotationCandidate, Icon: typeof CheckCircle2) => (
    <button
      key={candidateKey(c)}
      aria-pressed={candidate === candidateKey(c)}
      type="button"
      onClick={() => setPickedId(candidate === candidateKey(c) ? null : candidateKey(c))}
      className="inline-flex items-center gap-1 text-[11px] px-2 py-0.5 rounded-full font-semibold"
      style={{
        border: `1px solid ${candidate === candidateKey(c) ? ratingColor(c.rating) : T.line}`,
        color: ratingColor(c.rating),
        background: 'rgba(15,23,42,.45)',
      }}
    >
      <Icon className="w-3 h-3" aria-hidden="true" /> {c.candidate_crop}
    </button>
  );

  return (
    <section className="mb-3 rounded-2xl border p-3" style={{ borderColor: T.line, background: 'rgba(2,6,23,.35)' }} data-testid="planting-advisor" aria-label="ماذا أزرع؟">
      <div className="flex items-center gap-2 mb-2">
        <span className="inline-flex items-center gap-2 text-sm font-bold" style={{ color: T.ink }}>
          <RefreshCcw className="w-4 h-4 text-emerald-300" aria-hidden="true" /> ماذا أزرع بعد {response?.previous_crop ?? cropLabel}؟
        </span>
      </div>

      {suggestQ.isLoading ? (
        <div className="text-[11px]" style={{ color: T.faint }}>جارٍ حساب الدورة الزراعيّة…</div>
      ) : suggestQ.isError || !response ? (
        <div role="status">تعذّر تحميل اقتراحات الدورة الزراعية.</div>
      ) : !response.supported || !choices.length ? (
        <div role="status">{response.message_ar ?? 'لا تتوفر خيارات دورة لهذا المحصول.'}</div>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="text-xs" style={{ color: T.muted }}>
            التصنيف يخص تعاقب المحاصيل فقط. اختر محصولًا لفحص موعد زراعته وفق التقويم الوطني التقريبي.
          </div>
          <label className="flex flex-wrap items-center gap-2 text-xs" style={{ color: T.ink }}>
            تاريخ الزراعة المقترح
            <input type="date" value={date ?? ''} onChange={event => setProposed(event.target.value)}
              className="rounded border bg-slate-900 p-1" />
          </label>
          {proposed === null && month && zone && <small>حسب توقيت المزرعة ({zone})</small>}
          {groups.good.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-bold" style={{ color: '#86efac' }}>جيّد:</span>
              {groups.good.map((c) => pill(c, CheckCircle2))}
            </div>
          )}
          {groups.acceptable.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-bold" style={{ color: '#fde68a' }}>مقبول:</span>
              {groups.acceptable.map((c) => pill(c, MinusCircle))}
            </div>
          )}
          {groups.avoid.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-bold" style={{ color: '#fca5a5' }}>تجنّب:</span>
              {groups.avoid.map((c) => pill(c, XCircle))}
            </div>
          )}

          {/* تفاصيل المرشَّح: أسباب الدورة + ملاءمة الشهر الحاليّ (حكم الخادم) */}
          {picked && (
            <div className="flex flex-col gap-1 rounded-xl border p-2" style={{ borderColor: T.line, background: 'rgba(15,23,42,.35)' }}>
              <div className="text-[11px] font-bold" style={{ color: ratingColor(picked.rating) }}>
                {picked.candidate_crop} — {picked.rating_ar}
              </div>
              {picked.reasons_ar.map((r) => (
                <div key={r} className="text-[11px]" style={{ color: T.muted }}>• {r}</div>
              ))}
              <div role="status" className="text-xs" style={{ color: fitTone === 'unknown' ? T.muted : FIT_COLOR[fitTone] }}>
                {month == null ? 'اختر تاريخ الزراعة لفحص ملاءمة الشهر.'
                  : checkQ.isLoading || checkQ.isPlaceholderData ? 'جارٍ فحص موعد الزراعة…'
                  : !fit ? 'تعذّر فحص ملاءمة الشهر. حاول مرة أخرى.'
                  : !fit.supported ? fit.message_ar || 'لا يتوفر تقويم لهذا المحصول.'
                  : fitTone === 'unknown' || !fit.status_ar ? 'لم يتوفر حكم موثوق لموعد الزراعة.'
                  : [fit.status_ar, fit.advice_ar].filter(Boolean).join(' — ')}
              </div>
            </div>
          )}

          {operationStages.length > 0 && (
            <div className="rounded-xl border p-2 text-[11px]" style={{ borderColor: T.line, background: 'rgba(15,23,42,.30)', color: T.muted }}>
              تقويم العمليّات متاح لـ{picked?.candidate_crop ?? cropLabel}: {operationStages.length} مراحل. استخدم هدف «تتبّع مرحلة GDD» لربط المرحلة الحراريّة بالعمليّات.
            </div>
          )}
          {operationsQ.isError && <div role="status">تعذّر تحميل تقويم العمليات.</div>}
          {operations?.disabled && (
            <div className="text-[10px]" style={{ color: T.faint }}>تقويم العمليّات غير مفعّل لهذا المحصول حاليّاً.</div>
          )}

          {response?.yemen_note_ar && <div className="text-[10px]" style={{ color: T.faint }}>{response.yemen_note_ar}</div>}
          {response?.disclaimer_ar && <div className="text-[10px]" style={{ color: T.faint }}>{response.disclaimer_ar}</div>}
        </div>
      )}
    </section>
  );
}
