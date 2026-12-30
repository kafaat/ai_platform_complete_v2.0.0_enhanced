// Planting Advisor — يجيب «ماذا أزرع بعد محصولي؟» من محرّكات backend المُخزَّنة:
// rotation/suggest (ترتيب good/acceptable/avoid بأسباب يمنيّة مُوثَّقة) +
// planting/check (ملاءمة الشهر الحاليّ لحكم الخادم). صدق: الترتيب والأسباب
// والأحكام كلّها من الخادم — الواجهة تعرض ولا تعيد الحكم؛ محصول غير معروف يمرّ
// بـmessage_ar كما جاء؛ وdisclaimer الخادم («توجّه لا تفرض») يُعرَض.

import type { PlantingFit } from './yemeniCalendar';

export interface RotationCandidate {
  previous_crop: string;
  previous_crop_id?: string;
  candidate_crop_id?: string;
  candidate_crop: string;
  rating: 'good' | 'acceptable' | 'avoid' | string;
  rating_ar: string;
  reasons_ar: string[];
}

export interface RotationSuggestResponse {
  supported: boolean;
  previous_crop?: string;
  previous_crop_id?: string;
  ranked?: RotationCandidate[];
  yemen_note_ar?: string;
  disclaimer_ar?: string;
  message_ar?: string;
}

export interface GroupedCandidates {
  good: RotationCandidate[];
  acceptable: RotationCandidate[];
  avoid: RotationCandidate[];
}

/** تجميع المرشّحين بتصنيف الخادم — تصنيف غريب يُهمَل بصدق (لا يُخترَع رفّ له). */
export function groupRanked(resp: RotationSuggestResponse | null | undefined): GroupedCandidates {
  const g: GroupedCandidates = { good: [], acceptable: [], avoid: [] };
  if (!resp?.supported || !Array.isArray(resp.ranked)) return g;
  for (const c of resp.ranked) {
    if (!c?.candidate_crop || !Array.isArray(c.reasons_ar)) continue;
    if (c.rating === 'good') g.good.push(c);
    else if (c.rating === 'acceptable') g.acceptable.push(c);
    else if (c.rating === 'avoid') g.avoid.push(c);
  }
  return g;
}

export function ratingColor(rating: string | null | undefined): string {
  if (rating === 'good') return '#86efac';
  if (rating === 'acceptable') return '#fde68a';
  if (rating === 'avoid') return '#fca5a5';
  return '#64748b';
}

/** Older rotation responses only carry the Arabic label. */
export function candidateKey(candidate: RotationCandidate): string {
  return candidate.candidate_crop_id?.trim() || candidate.candidate_crop;
}

/** Accept a recorded place zone, following shared.farm_clock. Never assume UTC or device time. */
export function farmDateIso(zone: string | null | undefined, at: Date): string | null {
  if (!zone?.includes('/') || /^(Etc|posix|right|SystemV)\//i.test(zone)) return null;
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
    }).formatToParts(at);
    return ['year', 'month', 'day'].map(key => parts.find(p => p.type === key)?.value).join('-');
  } catch {
    return null;
  }
}

export function monthOfIso(dateIso: string | null | undefined): number | null {
  if (!dateIso || !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(dateIso) || dateIso.startsWith('0000')) return null;
  const date = new Date(dateIso + 'T00:00:00Z');
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== dateIso) return null;
  return date.getUTCMonth() + 1;
}

export type { PlantingFit };
