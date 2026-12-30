import { T } from '../ds';

/** قراءة لم تبدأ (جلسة غير مطابقة أو انقطاع): ليست قائمةً فارغة. */
export default function Unread({ what }: { what: string }) {
  return <div className="text-[11px]" style={{ color: T.muted }}>لم تُقرأ {what}. تحقّق من الاتصال أو أعد تسجيل الدخول.</div>;
}
