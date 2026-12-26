// Field terrain: the elevation model's numbers and its measured surface.
// Extracted from services/api.ts, which re-exports it (facade line budget).

import { kongApi } from './client';

// إحصاءات تضاريس الحقل (ارتفاع/انحدار/اتّجاه + حصاد المياه) من DEM حقيقيّ عبر
// المنصّة → raster-service. صدق: قد يعود `computed:false` بمصدره (لا DEM/لا bbox)
// وتعرضه الواجهة كحالة صادقة بدل رقم مفبرك.
export interface TerrainSurface {
  rows_m: (number | null)[][];
  dx_m: number;
  dy_m: number;
  /** خلايا النموذج المجموعة في كلّ نقطة [صفوف، أعمدة]. */
  block?: [number, number];
  /** خلايا كاملة خارج الرسم على الحافّتين [جنوب، شرق]. */
  left_out?: [number, number];
  /** "m" حين يعلنها النموذج، وnull حين لا يعلن وحدة ارتفاعه. */
  vertical_unit?: string | null;
  /** موضع أوّل نقطة [طول، عرض]، وخطوةٌ واحدة شرقاً وجنوباً بالدرجات. */
  lonlat?: { first: [number, number]; east: [number, number]; south: [number, number] };
}

export interface FieldTerrain {
  surface?: TerrainSurface;
  terrainSource?: { vertical_datum?: string; native_resolution_m?: number };
  computed: boolean;
  source?: string;
  reason?: string;
  user_message?: string;
  elevation_m?: { min: number | null; max: number | null; mean: number | null };
  slope_deg?: { min: number; max: number; mean: number };
  flat_pct?: number;
  steep_pct?: number;
  dominant_aspect?: string | null;
  water_harvesting?: { recommended_technique?: string; suitability?: string };
}

export const fetchFieldTerrain = (fieldId: string): Promise<FieldTerrain> =>
  kongApi.get(`/api/v1/fields/${fieldId}/terrain`, { params: { include_surface: true } }).then((r) => {
    // الخادم يُرجِع تفسير enrich_terrain + dem_auto_fill.computed (المظروف الخام من
    // حساب DEM الحيّ). نقرأ الكتلة المحسوبة؛ غيابها ⇒ computed=false صادق.
    const c = r.data?.dem_auto_fill?.computed;
    const preview = r.data?.terrain_preview;
    const valid = preview?.field_id === fieldId;
    return {
      ...(c && typeof c === 'object' && c.field_id === fieldId ? c : { computed: false }),
      surface: valid ? preview.surface : undefined,
      terrainSource: valid ? preview.source : undefined,
    } as FieldTerrain;
  });
