// قراءة إشارات الحقل الحيّة من ردود المنتجين كما هي فعلاً — مصدرٌ واحد لعرض الفلاح
// (MapHub) بدل قراءة مفاتيح لا يُصدرها أحد.
//
// AG-01 (تدقيق المصطلحات 2026-12-04): fetchPlatformWeather يُطبّع اليوم إلى
// {tmax, rain, wind_max_ms, …}، بينما كان MapHub يقرأ temp_max_c/wind_speed_m_s/rain_mm/
// precipitation_mm — فبطاقة خطر الطقس «لا تنبّؤ» دائماً، ومجموع المطر يُختلَق 0 بـ`?? 0`
// فيقول عقل الماء «اسقِ الآن» قبل مطر 15مم. AG-02: خدمة الغطاء تعيد ndvi:{current}، وكان
// المستهلك ينتظر عدداً في ndvi/mean_ndvi فيقول «لا NDVI حيّ» لحقلٍ مرصود.
// الأشكال القديمة تبقى مقروءة؛ والغائب يبقى null — لا يتحوّل صفراً أبداً.

function finite(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function bounded(value: unknown, maximum: number): number | null {
  const n = finite(value);
  return n != null && n >= 0 && n <= maximum ? n : null;
}

export interface NdviClassification {
  semantics: string | null;
  agronomicHealthAssessed: boolean | null;
  abstentionReason: string | null;
  noteAr: string | null;
}

/** Observation and its qualifications travel together to the farmer card. */
export interface CurrentNdviSignal {
  value: number | null;
  available: boolean | null;
  source: string | null;
  realData: boolean | null;
  acquisitionDate: string | null;
  dataAvailableAt: string | null;
  sceneId: string | null;
  qualityScore: number | null;
  validPixelPct: number | null;
  algorithmVersion: string | null;
  qaMaskVersion: string | null;
  unavailableReason: string | null;
  warningAr: string | null;
  classification: NdviClassification | null;
}

export const NDVI_GREENNESS_ONLY_NOTE =
  'يعرض هذا المؤشّر خضرة الغطاء؛ لا يكفي NDVI وحده لتقييم صحّة المحصول.';

export function ndviAbstentionNote(signal?: CurrentNdviSignal | null): string {
  const c = signal?.classification;
  if (c?.abstentionReason === 'crop_stage_and_season_context_unavailable') {
    return 'لم تُقيَّم صحّة المحصول لغياب مرحلة النموّ والموسم؛ المعروض تصنيف لخضرة الغطاء.';
  }
  if (c?.agronomicHealthAssessed === false || c?.semantics?.startsWith('canopy_greenness')) {
    return 'لم تُقيَّم صحّة المحصول؛ المعروض تصنيف لخضرة الغطاء فقط.';
  }
  return NDVI_GREENNESS_ONLY_NOTE;
}

/** يومُ توقّعٍ بأيّ من الشكلين: المُطبَّع (tmax/rain/wind_max_ms) أو القديم الخام. */
export interface ForecastDayLike {
  tmax?: number | null;
  rain?: number | null;
  wind_max_ms?: number | null;
  temp_max_c?: number | null;
  rain_mm?: number | null;
  precipitation_mm?: number | null;
  wind_speed_m_s?: number | null;
}

export interface FarmerWeather {
  tempMaxC: number | null;
  /** الرياح العظمى اليوميّة على 10م (m/s) — تقريبٌ لعتبة البطاقة ≥10م/ث. */
  windMs: number | null;
  rainMm: number | null;
}

export function farmerWeatherFromDay(day: ForecastDayLike | null | undefined): FarmerWeather | null {
  if (!day) return null;
  return {
    tempMaxC: finite(day.tmax) ?? finite(day.temp_max_c),
    windMs: finite(day.wind_max_ms) ?? finite(day.wind_speed_m_s),
    rainMm: finite(day.rain) ?? finite(day.rain_mm) ?? finite(day.precipitation_mm),
  };
}

/** مجموع مطر أوّل `days` أيّام. أيّ يوم بلا قياس ⇒ null (لا نجمع غياباً على أنّه صفر). */
export function forecastRainSum(daily: ForecastDayLike[] | null | undefined, days = 3): number | null {
  if (!Number.isSafeInteger(days) || days < 1 || !daily || daily.length < days) return null;
  const upcoming = daily.slice(0, days);
  let total = 0;
  for (const day of upcoming) {
    const rain = farmerWeatherFromDay(day)?.rainMm ?? null;
    if (rain == null || rain < 0) return null;
    total += rain;
    if (!Number.isFinite(total)) return null;
  }
  return total;
}

/** NDVI الحاليّ من ردّ خدمة الغطاء: ndvi:{current} (الحاليّ) أو ndvi عدديّ/mean_ndvi (قديم). */
export function ndviFromCurrentResponse(data: unknown): number | null {
  if (!data || typeof data !== 'object') return null;
  const d = data as { available?: unknown; ndvi?: unknown; mean_ndvi?: unknown };
  if (d.available === false) return null;
  if (typeof d.ndvi === 'number') return finite(d.ndvi);
  if (d.ndvi && typeof d.ndvi === 'object') {
    if ('current' in d.ndvi) return finite((d.ndvi as { current?: unknown }).current);
  }
  return finite(d.mean_ndvi);
}

/** Keep producer metadata even when the observation is unavailable. Unknown is never 0. */
export function ndviSignalFromCurrentResponse(data: unknown): CurrentNdviSignal {
  const d = data && typeof data === 'object' ? data as Record<string, unknown> : {};
  const raw = d.classification;
  const c = raw && typeof raw === 'object' ? raw as Record<string, unknown> : null;
  return {
    value: ndviFromCurrentResponse(data),
    available: typeof d.available === 'boolean' ? d.available : null,
    source: text(d.data_source),
    realData: typeof d.real_data === 'boolean' ? d.real_data : null,
    acquisitionDate: text(d.acquisition_date),
    dataAvailableAt: text(d.data_available_at),
    sceneId: text(d.scene_id),
    qualityScore: bounded(d.quality_score, 1),
    validPixelPct: bounded(d.valid_pixel_pct, 100),
    algorithmVersion: text(d.algorithm_version),
    qaMaskVersion: text(d.qa_mask_version),
    unavailableReason: text(d.reason),
    warningAr: text(d.warning_ar),
    classification: c ? {
      semantics: text(c.semantics),
      agronomicHealthAssessed: typeof c.agronomic_health_assessed === 'boolean'
        ? c.agronomic_health_assessed : null,
      abstentionReason: text(c.abstention_reason),
      noteAr: text(c.note_ar),
    } : null,
  };
}


export interface NdviProvenance {
  source: string | null;
  acquiredAt: string | null;
  qualityScore: number | null;
  validPixelPct: number | null;
}

export function ndviProvenanceFromCurrentResponse(data: unknown): NdviProvenance | null {
  const signal = ndviSignalFromCurrentResponse(data);
  if (signal.available !== true || signal.value == null) return null;
  return { source: signal.source, acquiredAt: signal.acquisitionDate,
    qualityScore: signal.qualityScore, validPixelPct: signal.validPixelPct };
}
