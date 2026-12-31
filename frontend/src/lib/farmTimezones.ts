// توقيت المزرعة (ADR-0063): اسم مكان في IANA، لا فرقٌ بالساعات ولا ساعة الجهاز.
// ما يُملأ من الدولة في «إنشاء مزرعة»، وأوّل ما يظهر في قائمة الإعدادات.
export const COUNTRY_TIMEZONES: Record<string, string> = {
  'اليمن': 'Asia/Aden',
  'السعودية': 'Asia/Riyadh',
  'الإمارات': 'Asia/Dubai',
  'عُمان': 'Asia/Muscat',
  'مصر': 'Africa/Cairo',
  'الأردن': 'Asia/Amman',
};

/** أسماء المناطق للقائمة: القريبة أوّلًا، ثم ما يعرفه المتصفّح. والخادم هو من يقبل أو يرفض. */
export function timezoneNames(): string[] {
  const near = Object.values(COUNTRY_TIMEZONES);
  // ليس في مكتبة الأنواع المضبوطة للمشروع (ES2022.Intl)، ولا في المتصفّحات القديمة.
  const known = (Intl as { supportedValuesOf?: (of: 'timeZone') => string[] }).supportedValuesOf?.('timeZone') ?? [];
  return [...new Set([...near, ...known.filter((name) => name.includes('/') && !name.startsWith('Etc/'))])];
}

/** فرق المنطقة عن UTC بالدقائق في لحظة، أو null إن لم يعرفها المتصفّح. */
export function offsetMinutes(zone: string, at = new Date()): number | null {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: zone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric',
    }).formatToParts(at);
    const of = (type: string) => Number(parts.find((part) => part.type === type)?.value);
    const wall = Date.UTC(of('year'), of('month') - 1, of('day'), of('hour'), of('minute'));
    return Math.round((wall - Math.floor(at.getTime() / 60_000) * 60_000) / 60_000);
  } catch {
    return null;
  }
}

/** ساعةٌ كُتبت على توقيت المزرعة كما تُقرأ على UTC، واليوم الذي تقع فيه نسبةً إلى يوم المزرعة. */
export function inUtc(clock: string, offset: number): { time: string; day: -1 | 0 | 1 } {
  const [hours, minutes] = clock.split(':').map(Number);
  const at = hours * 60 + minutes - offset;
  const wrapped = ((at % 1440) + 1440) % 1440;
  const two = (n: number) => String(n).padStart(2, '0');
  return { time: `${two(Math.floor(wrapped / 60))}:${two(wrapped % 60)}`, day: at < 0 ? -1 : at >= 1440 ? 1 : 0 };
}
