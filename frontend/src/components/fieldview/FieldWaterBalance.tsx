import { useRef, useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ShieldAlert } from 'lucide-react';
import type { AppliedWaterHold } from '../../hooks/useFieldIrrigationRecommendation';
import { parseMeasure } from '../../lib/irrigationDecisionAids';
import { kongApi } from '../../services/api';
import { T } from '../ds';

interface Props {
  fieldId: string;
  /** غيابه = لم يصل جواب الخادم أو لا إيقاف: يبقى الإدخال متاحاً. */
  hold: AppliedWaterHold | null | undefined;
  /** سعة ماء التربة كما أعلنها الخادم — لتنبيه من كتب كمّيّة ريٍّ مكان الاستنزاف. */
  tawMm?: number | null;
}

/** يوم الدفتر بتوقيت الخادم الافتراضيّ (WATER_LEDGER_TIMEZONE = Asia/Aden)، لا بتوقيت الجهاز. */
export function ledgerDay(offset = 0): string {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Aden', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(Date.now() + offset * 86_400_000);
}

function refusal(error: unknown): string {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  const detail = response?.data?.detail;
  // ردّ بوّابة (502/504) ليس ردّ الخادم: قد يكون القيد كُتِب.
  if (!response || ((response.status ?? 500) >= 500 && typeof detail !== 'string'))
    return 'لم يصل ردّ الخادم، فلا يُعرَف هل حُفِظ الرصيد. أعِد الإرسال بالأرقام نفسها: لا يتكرّر القيد.';
  if (response.status === 403) return 'لا تملك صلاحية تعديل هذا الحقل. لم يُحفَظ شيء.';
  return `لم يُحفَظ الرصيد. ${typeof detail === 'string' ? detail : ''}`.trim();
}

const inputStyle = { border: `1px solid ${T.line}`, background: 'rgba(2,6,23,.5)', color: T.ink } as const;

/** سبب إيقاف رصيد ماء الحقل، وإدخال استنزاف يحرّره. الرقم يُكتَب كما قاسه الإنسان: لا قيمة مقترَحة. */
export default function FieldWaterBalance({ fieldId, hold, tawMm }: Props) {
  const queryClient = useQueryClient();
  const [chosenDay, setChosenDay] = useState<string | null>(null);
  const day = chosenDay ?? ledgerDay(); // ما لم يُختَر يومٌ: يوم الإرسال، لا يوم فتح الصفحة
  const [depletion, setDepletion] = useState('');
  const [ended, setEnded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const sending = useRef(false);

  const value = parseMeasure(depletion);
  const ready = day !== '' && day <= ledgerDay(1) && value != null && value >= 0 && ended;

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || sending.current) return;
    sending.current = true; // حالة React تتأخّر دورةً: نقرتان متتاليتان لا تُرسِلان مرّتين
    void save().finally(() => { sending.current = false; });
  }

  async function save() {
    setBusy(true);
    setMessage('');
    try {
      const { data } = await kongApi.post(`/api/v1/fields/${encodeURIComponent(fieldId)}/water-ledger`, {
        ledger_date: day,
        depletion_mm: value,
      });
      const note = (data as { note_ar?: unknown } | undefined)?.note_ar;
      setMessage(`حُفِظ استنزاف يوم ${day}. ${typeof note === 'string' ? note : 'يُعاد الآن فحص الحقل.'}`);
      setEnded(false);
      // الحقل الذي حُفِظ له، ولو انتقل المستخدم إلى غيره؛ والخادم وحده يقول هل تحرَّر.
      // طلبٌ بدأ قبل الحفظ قد يحمل جواباً أقدم منه: يُلغى قبل السؤال من جديد.
      const queryKey = ['field-irrigation-recommendation', fieldId];
      void queryClient.cancelQueries({ queryKey }).then(() => queryClient.invalidateQueries({ queryKey }));
    } catch (error) {
      setMessage(refusal(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-1.5 rounded-xl border p-2 text-[11px]" style={{ borderColor: hold ? '#7c2d12' : T.line, color: T.ink }}>
      {hold && (
        <div role="alert">
          <div className="inline-flex items-center gap-1.5 text-[12px] font-bold" style={{ color: '#fdba74' }}>
            <ShieldAlert className="w-3.5 h-3.5" aria-hidden="true" /> رصيد ماء الحقل موقوف
          </div>
          <p>{hold.message_ar}</p>
          <ul className="ps-4 list-disc max-h-32 overflow-y-auto" style={{ color: T.muted }}>
            {hold.reasons.map((reason, index) => (
              <li key={index}>{reason.text_ar}{reason.record && <> (<bdi>{reason.record}</bdi>)</>}</li>
            ))}
          </ul>
        </div>
      )}
      <details open={hold != null}>
        <summary>إدخال استنزاف مقيس للحقل</summary>
        <p style={{ color: T.muted }}>الاستنزاف: ما ينقص التربة من الماء عن سعتها الحقليّة. صفر يعني أنّها ممتلئة. ليس كمّيّة الريّ ولا نسبة الرطوبة.</p>
        <form onSubmit={submit} className="flex flex-wrap items-center gap-1.5 pt-1.5">
          <label htmlFor="fwb-day">اليوم</label>
          <input id="fwb-day" type="date" required max={ledgerDay(1)} value={day} onChange={(e) => setChosenDay(e.target.value)} className="px-2 py-0.5 rounded-lg" style={inputStyle} />
          <label htmlFor="fwb-depletion">الاستنزاف (مم)</label>
          <input id="fwb-depletion" type="number" step="any" min="0" required value={depletion} onChange={(e) => setDepletion(e.target.value)} placeholder="من قياس" className="w-20 px-2 py-0.5 rounded-lg" style={inputStyle} />
          <label className="inline-flex items-center gap-1">
            <input type="checkbox" checked={ended} onChange={(e) => setEnded(e.target.checked)} />
            انتهى كلّ ريّ في الحقل والصمّامات مغلقة
          </label>
          <button type="submit" disabled={!ready || busy} className="px-2.5 py-0.5 rounded-lg font-bold disabled:opacity-50" style={inputStyle}>
            {busy ? 'جارٍ الحفظ…' : 'احفظ الرصيد'}
          </button>
        </form>
        {value != null && tawMm != null && value > tawMm && (
          <p style={{ color: '#fdba74' }}>أكبر من سعة ماء تربة الحقل المعلَنة ({tawMm} مم). راجِع الرقم قبل الحفظ.</p>
        )}
      </details>
      <p role="status">{message}</p>
    </div>
  );
}
