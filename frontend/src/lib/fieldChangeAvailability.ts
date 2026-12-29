/** Rendering policy for the field-change API: source reality is not comparability. */
export interface FieldChangeAvailability {
  available: boolean;
  real_data?: boolean;
  status?: string;
  reason_codes?: string[];
  note?: string;
}

/** Which change the map counts, when it is not this service's own default. Empty otherwise. */
export function changeThresholdNote(thresholds?: { slight?: unknown; slight_from?: unknown } | null): string {
  const value = thresholds?.slight;
  const limit = typeof value === 'number' && Number.isFinite(value) ? ` (${value})` : '';
  if (thresholds?.slight_from === 'farm_setting') {
    return `أصغر تغيّر محسوب هنا من إعداد المزرعة${limit}، لا من الحدّ الافتراضي.`;
  }
  if (thresholds?.slight_from === 'service_default_farm_value_unread') {
    return `تعذّرت قراءة إعداد المزرعة لأصغر تغيّر، فاستُعمل الحدّ الافتراضي${limit}.`;
  }
  return '';
}

/** Human-readable refusal; never mislabel real imagery as missing when comparison fails. */
export function unavailableFieldChangeMessage(change: FieldChangeAvailability): string {
  if (typeof change.note === 'string' && change.note.trim()) return change.note;
  if (change.real_data === true) {
    if (change.reason_codes?.includes('no_common_valid_pixels')) {
      return 'توجد صور COG حقيقيّة للتاريخين، لكن لا توجد بكسلات صالحة مشتركة؛ المقارنة غير قابلة للتقييم.';
    }
    return 'توجد صور COG حقيقيّة، لكن لم تتحقّق شروط تقييم التغيّر؛ لا نتيجة تغيّر محسوبة.';
  }
  return 'لا توجد بيانات COG حقيقيّة لأحد التاريخين — لا تغيّر محسوب.';
}
