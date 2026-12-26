import type { FieldImageryDateOption } from '../../services/api';
import { acquisitionUtcDay } from '../../lib/dates';

// هل لـ(مؤشّر، تاريخ) COG محفوظ؟ — قاعدة واحدة لاختيار مصدر البلاطات في كلّ لوحة.
// ───────────────────────────────────────────────────────────────
// إصلاح «الطبقة الورديّة»: حين يكون للتاريخ COG محفوظ للمؤشّر نقرأ الطبقة المحفوظة من
// raster_assets عبر /tiles بدل تصيير CDSE الحيّ /cdse-tiles. نشترط إدراج المؤشّر صراحةً
// في indices (لا ارتداد «indices فارغة ⇒ نعم»): عند الشكّ نبقى على المسار الحيّ الذي
// يُصيّر دائماً. TrueColor يُحفَظ كـCOG RGBA مثل المؤشرات؛ وsalinity تُحفَظ باسم NDSI.
// لا تبديل بلا مؤشّر.
//
// كانت القاعدة مُضمَّنة في MapHub للعرض المفرد فقط، فلوحتا المقارنة (CompareMap) لم
// تستقبلاها وسقطتا دائماً إلى /cdse-tiles حتّى لتاريخ له COG (P2-FE-1). الآن تُشتقّ لكلّ
// لوحة من (مؤشّرها، تاريخها) بنفس الدالّة.

export interface PersistedCogDate {
  date: string;
  has_cog?: boolean;
  indices?: string[];
  ready_indices?: string[];
}

export function persistedCogIndexName(indicatorId: string | null | undefined): string | null {
  if (!indicatorId) return null;
  return indicatorId === 'salinity' ? 'NDSI' : indicatorId.toUpperCase();
}

// May a day be counted for a layer? The list is not proof here as it is below: a day that names no
// product is not hidden without evidence.
export function dayServesLayer(layer: string | null | undefined, day: PersistedCogDate): boolean {
  const needle = persistedCogIndexName(layer);
  if (!needle) return true;
  const has = (products: string[]) => products.some((i) => String(i).toUpperCase() === needle);
  if (day.ready_indices) return has(day.ready_indices);
  const products = day.indices ?? [];
  // The raw image is asked for without an index. An older raster-service then says of a day with
  // several products that one is ready, not which.
  if (needle === 'TRUECOLOR') return products.length === 1 && has(products);
  return !products.length || has(products);
}

// date: تاريخ اللوحة؛ 'latest'/فارغ ⇒ أيّ تاريخ محفوظ للمؤشّر (الخادم يختار أحدثها).
export function dateHasPersistedCog(
  indicatorId: string | null | undefined,
  date: string | null | undefined,
  dates: readonly PersistedCogDate[],
): boolean {
  const needle = persistedCogIndexName(indicatorId);
  if (!needle) return false;
  const hasIndicatorCog = (d: PersistedCogDate) => {
    const products = d.ready_indices ?? d.indices;
    return !!d.has_cog && Array.isArray(products) &&
      products.some((i) => String(i).toUpperCase() === needle);
  };
  if (!date || date === 'latest') return dates.some(d => acquisitionUtcDay(d.date) && hasIndicatorCog(d));
  const day = acquisitionUtcDay(date);
  return !!day && dates.some(d => acquisitionUtcDay(d.date) === day && hasIndicatorCog(d));
}

type Fields = Record<string, unknown>;
const fieldsOf = (value: unknown): Fields | undefined =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Fields : undefined;

// The scene a product of the day comes from, whole or not at all: its name, hour and cloud are never
// put together from two scenes.
// `named`: only a scene that has its name; without it the figures are the image's own all the same.
function sceneOf(day: FieldImageryDateOption, product: string, ready: boolean, named = true): Fields | undefined {
  const usable = (scene: Fields | undefined) => {
    const taken = scene?.acquisition_datetime;
    return (!named || (typeof scene?.scene_id === 'string' && scene.scene_id.trim() !== '')) &&
      (taken == null || (typeof taken === 'string' && acquisitionUtcDay(taken) === day.date)) ? scene : undefined;
  };
  if (day.scene_by_index === undefined && day.provider_scene === undefined) {
    // An older raster-service names one scene for the whole day: it is this product's only if the day
    // has no other. The raw image is asked for without an index, so there an empty list proves nothing.
    const only = day.indices?.length ? day.indices.length === 1 && day.indices[0] === product
      : !day.has_cog || product !== 'truecolor';
    return only ? usable({ ...day }) : undefined;
  }
  const byIndex = fieldsOf(day.scene_by_index);
  const own = byIndex && Object.prototype.hasOwnProperty.call(byIndex, product) ? usable(fieldsOf(byIndex[product])) : undefined;
  // The scene the provider lists is one to prepare: it says nothing of an image already made.
  return own ?? (ready ? undefined : usable(fieldsOf(day.provider_scene)));
}

// The day as `now` tells it, with the scene of the layer shown in place of the day's representative,
// which may be another product's. `before`: an older answer about the same day.
export function bindImageryScene(
  now: FieldImageryDateOption,
  before: FieldImageryDateOption | undefined,
  layer: string | null | undefined,
): FieldImageryDateOption {
  const product = persistedCogIndexName(layer)?.toLowerCase();
  if (!product) return now;
  const ready = !!now.has_cog && dayServesLayer(layer, now);
  const told = sceneOf(now, product, ready);
  const known = before && sceneOf(before, product, ready);
  const scene = told ?? known ?? (ready ? sceneOf(now, product, ready, false) : undefined);
  const same = scene && known?.scene_id === scene.scene_id ? known : undefined;
  const text = (name: string) => [scene?.[name], same?.[name]].find((v) => typeof v === 'string') as string | undefined ?? null;
  // The figures of one answer belong together: they are taken from the first that has any.
  const clouds = ['cloud_pct', 'cloud_cover', 'scene_cloud_pct', 'aoi_cloud_pct', 'clear_pct'] as const;
  const pct = (v: unknown) => (typeof v === 'number' && v >= 0 && v <= 100 ? v : null);
  const figures = [scene, same].find((v) => v && clouds.some((name) => pct(v[name]) != null));
  return {
    ...now,
    scene_id: text('scene_id'),
    acquisition_datetime: text('acquisition_datetime'),
    ...Object.fromEntries(clouds.map((name) => [name, pct(figures?.[name])])),
    quality_label: typeof figures?.quality_label === 'string' ? figures.quality_label : null,
  };
}
