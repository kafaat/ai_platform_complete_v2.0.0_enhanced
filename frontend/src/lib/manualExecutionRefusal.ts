import { refused } from './farmAssets';

const WORDS: Record<string, string> = {
  EXECUTION_WINDOW_EXPIRED: 'انتهت فترة التشغيل المعتمدة. أنشئ خطة جديدة.',
  EXECUTION_WINDOW_NOT_OPEN: 'لم تبدأ فترة التشغيل المعتمدة بعد.',
  APPROVED_PLAN_NOT_FOUND: 'لم تعد الخطة المعتمدة موجودة.',
  AQUIFER_MANUAL_RESERVATION_REQUIRED: 'لا حجز ماء لهذه العملية. اعتمدها أولًا.',
  AQUIFER_MANUAL_RESERVATION_NOT_LIVE: 'حجز الماء لهذه العملية لم يعد ساريًا.',
  AQUIFER_MANUAL_RESERVATION_LAPSED: 'انتهت مدة حجز الماء لهذه العملية.',
  EXECUTION_MUST_BE_STOPPED_BEFORE_CONFIRMATION: 'أوقف الري قبل تأكيد التنفيذ.',
  VERIFIER_MUST_BE_INDEPENDENT: 'يلزم أن يتحقق شخص غير الذي أكّد التنفيذ.',
  VERIFIED_WATER_NOT_BOOKED: 'لم يُسجَّل الماء في الدفتر. راجع كفاءة نظام الري وسجل ذلك اليوم.',
};

/** Why a step of a manual irrigation was not recorded; without a clear no, it may have been. */
export function manualExecutionRefusal(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } } | null)?.response?.data?.detail;
  const named = detail && typeof detail === 'object' && !Array.isArray(detail)
    ? detail as { message_ar?: unknown; code?: unknown } : null;
  const no = refused(error, WORDS);
  if (no === undefined) return 'لم يؤكّد الخادم الحفظ. راجع حالة العملية قبل المحاولة مجددًا.';
  if (typeof named?.message_ar === 'string' && named.message_ar) return named.message_ar;
  const code = typeof detail === 'string' ? detail : named?.code;
  return typeof code === 'string' && !WORDS[code] && /^[\w:>-]{1,120}$/.test(code) ? `${no} السبب: ${code}` : no;
}
