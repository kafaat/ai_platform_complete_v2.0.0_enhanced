import { western } from './sessionRequests';

/** What the asset screens share: the register's words, its answers and how a place is typed. */
export const KIND = {
  well: 'بئر', pump: 'مضخة', pivot: 'رشاش محوري', valve: 'صمام', tank: 'خزان',
  main_line: 'خط رئيسي', road: 'طريق', building: 'مبنى',
};
export const STATUS = {
  planned: 'مخطط', under_construction: 'قيد الإنشاء', in_service: 'في الخدمة',
  out_of_service: 'خارج الخدمة', retired: 'متقاعد',
};
export type Kind = keyof typeof KIND;
export type Status = keyof typeof STATUS;
export type Geometry = { type: 'Point' | 'LineString' | 'Polygon'; coordinates: unknown[] };
export type State = { name: string; status: Status; parent_asset_id: string | null; geometry: Geometry | null };
export type Asset = State & { asset_id: string; kind: Kind; revision: number; as_built_version: number | null };
export type Revision = State & { revision: number; reason: string; recorded_by: string; recorded_at: string };
export type Row = {
  key: string; design?: unknown; as_built?: unknown; difference?: number; difference_pct?: number | null; offset_m?: number;
  status: 'matches' | 'differs' | 'as_built_unknown' | 'design_unknown' | 'not_in_design' | 'register_unknown';
};
export type AsBuilt = {
  version: number; comparison: Row[]; difference_reason: string | null; design_specification_id: string | null;
  design_relation: 'same_field' | 'not_checkable' | null; newer_design_exists: boolean;
  measurements: Record<string, { unit: string | null }>; recorded_by: string; recorded_at: string;
  design_comparison: { result: string; measured: number; compared: number };
};
export type Design = {
  design: { specification_id: string; digest: string }; quantities: Record<string, unknown>; source_reference: string; observed_at: string;
};
export type Detail = Omit<Asset, 'as_built_version'> & {
  reference: { type: string; id: string; current: Record<string, unknown> | null } | null;
  revisions: Revision[]; revisions_truncated: boolean; designs: Design[]; designs_truncated: boolean;
  as_built: AsBuilt[]; as_built_truncated: boolean;
};
// The keys asset designs use (sahool-platform, DesignQuantities); the name fixes the unit.
export const QUANTITY: Record<string, [string, string]> = {
  flow_lps: ['التدفق', 'ل/ث'], pressure_bar: ['الضغط', 'بار'], power_kw: ['القدرة', 'ك.واط'], length_m: ['الطول', 'م'],
  depth_m: ['العمق', 'م'], internal_diameter_mm: ['القطر الداخلي', 'مم'], volume_m3: ['الحجم', 'م³'],
  irrigated_area_ha: ['المساحة المروية', 'هـ'], application_efficiency: ['كفاءة الإضافة', 'من 1'],
};
export const COMPARED: Record<Row['status'], string> = {
  matches: 'مطابق', differs: 'مختلف', as_built_unknown: 'لم يُقَس', design_unknown: 'التصميم لا يذكر قيمته',
  not_in_design: 'ليس في التصميم', register_unknown: 'لا موقع مسجلًا للمقارنة',
};
export const RESULT: Record<string, string> = {
  no_design: 'سُجّل بلا تصميم محفوظ، فلم يُقارَن بشيء.',
  nothing_compared: 'لا شيء مما قيس مذكور في التصميم، فلم تُقارَن أي كمية.',
  differs: 'ما رُكّب يختلف عن التصميم.',
  some_compared_match: 'ما أمكنت مقارنته من الكميات مطابق، وبعض ما قيس لا يذكره التصميم.',
  all_compared_match: 'كل الكميات المقيسة مطابقة للتصميم.',
};
/** Units of the same quantities as the service stores them for one the design does not name. */
export const UNIT: Record<string, string> = {
  flow_lps: 'L/s', pressure_bar: 'bar', power_kw: 'kW', length_m: 'm', depth_m: 'm', internal_diameter_mm: 'mm',
  volume_m3: 'm3', irrigated_area_ha: 'ha', application_efficiency: 'fraction',
};
// The names field-management-service and v320's guards answer with.
export const REFUSAL: Record<string, string> = {
  asset_revision_conflict: 'تغيّر الأصل منذ فتحه. راجع حالته الآن ثم أعد التعديل.',
  asset_retired: 'الأصل متقاعد، ولا يُعدَّل.',
  asset_parent_retired: 'الأصل الأعلى متقاعد. اختر غيره.',
  asset_parent_cycle: 'لا يصح أن يتبع الأصل أصلًا يتبعه.',
  asset_reference_already_registered: 'هذا السجل مرتبط بأصل آخر غير متقاعد.',
  asset_reference_kind_mismatch: 'السجل المرتبط من نوع آخر.',
  asset_reference_other_farm: 'السجل المرتبط لمزرعة أخرى.',
  asset_reference_farm_unknown: 'مزرعة السجل المرتبط غير معروفة.',
  reference_not_found: 'لم يُعثر على السجل المرتبط أو الأصل الأعلى.',
  geometry_type_not_for_this_asset: 'شكل الموقع لا يناسب هذا النوع.',
  farm_not_found: 'المزرعة غير موجودة.',
  farm_access_denied: 'لا صلاحية لك على هذه المزرعة.',
  as_built_version_conflict: 'سُجّلت نسخة أخرى منذ فتح الأصل. راجعها ثم أعد التسجيل.',
  as_built_evidence_not_reviewed: 'التفتيش لحقل في مزرعة أخرى، أو نتيجته غير معتمدة أو تغيّرت بعد اعتمادها.',
  inspection_evidence_not_found: 'لم يُعثر على نتيجة التفتيش المعتمدة.',
  design_not_found: 'لم يُعثر على التصميم في هذه المزرعة.',
  design_reference_mismatch: 'تغيّر التصميم منذ فتحه. أعد فتح الأصل.',
  design_not_for_asset: 'هذا التصميم لأصل آخر.',
  asset_not_found: 'الأصل غير موجود في هذه المزرعة.',
  changed_concurrently: 'تغيّرت بيانات مرتبطة أثناء الحفظ، فلم يُحفظ شيء. أعد المحاولة.',
  value_refused: 'لم يُحفظ: في النموذج قيمة لا يقبلها السجل.',
  permission_denied: 'دورك لا يسمح بهذا الإجراء.',
  account_inactive_or_role_changed: 'حسابك موقوف أو تغيّر دوره. سجّل الدخول من جديد.',
};

const responseOf = (error: unknown) =>
  (error as { response?: { status?: number; data?: { detail?: unknown } } } | null)?.response;

/** Whether the service said no. After any other failure, a 503 too, the change may have been stored. */
export function answered(error: unknown): boolean {
  const status = responseOf(error)?.status ?? 0;
  return status >= 400 && status < 500 && status !== 408;
}

/** The name a refusal carries: the whole detail, or its `code` or `error`. */
function codeOf(error: unknown): string {
  const detail = responseOf(error)?.data?.detail as string | { code?: unknown; error?: unknown } | null | undefined;
  const code = typeof detail === 'string' ? detail : detail?.code ?? detail?.error;
  return typeof code === 'string' ? code : '';
}

/** The refusal in the reader's words, or undefined when the service did not answer. */
export function refused(error: unknown, words: Record<string, string> = {}): string | undefined {
  if (!answered(error)) return undefined;
  const [code, status] = [codeOf(error), responseOf(error)?.status];
  return words[code] ?? REFUSAL[code] ?? (/[\u0600-\u06ff]/.test(code) ? code
    : status === 422 ? REFUSAL.value_refused
      : status === 429 ? 'طلبات كثيرة على الخادم الآن. انتظر دقيقة ثم أعد المحاولة.' : `رفض الخادم الطلب (${status}).`);
}
export const refusal = (error: unknown) => refused(error) ?? 'تعذّر تأكيد الحفظ. راجع السجل قبل المحاولة مجددًا.';

/** A read with nothing to show: none came yet, or the service now says it is not the reader's to see or
 *  is gone. After any other failure, too many requests included, what came before stays on the page, and
 *  so does an open form. */
export const unread = (query: { data?: unknown; error: unknown }) =>
  query.data === undefined || [401, 403, 404].includes(responseOf(query.error)?.status ?? 0);

export const FIELD = 'mt-1 block w-full max-w-md rounded border bg-white px-2 py-1';
export const BUTTON = 'self-start rounded border px-3 py-1 disabled:opacity-50';
export const when = (value: string) => new Date(value).toLocaleString('ar');
export const farmPath = (farmId: string) => '/api/v1/field-tasks/farms/' + encodeURIComponent(farmId) + '/assets';
/** The day a drawing was issued is kept as midnight UTC, and is the same day everywhere. */
export const issued = (value: string) => {
  const at = new Date(value);
  return at.getTime() % 86_400_000 === 0 ? at.toLocaleDateString('ar', { timeZone: 'UTC' }) : when(value);
};
// Twelve digits: all that a form takes for a usual quantity, without the noise of a subtraction.
export const shown = (value: unknown) => value === null || value === undefined ? '—'
  : typeof value === 'number' ? String(Number(value.toPrecision(12))) : String(value);

/** The number as typed, null for an empty box, undefined while it is not a number. */
export function amount(text: string): number | null | undefined {
  const value = western(text);
  if (!value) return null;
  return /^-?\d{1,12}(\.\d{1,6})?$/.test(value) ? Number(value) : undefined;
}

/** The point as typed: a geometry, null for "not known", undefined while it is not a place on Earth. */
export function point(lon: string, lat: string): Geometry | null | undefined {
  const [x, y] = [western(lon), western(lat)];
  if (!x && !y) return null;
  const at = [x, y].map(text => /^-?\d{1,3}(\.\d+)?$/.test(text) ? Number(text) : NaN);
  return Math.abs(at[0]) <= 180 && Math.abs(at[1]) <= 90 ? { type: 'Point', coordinates: at } : undefined;
}
