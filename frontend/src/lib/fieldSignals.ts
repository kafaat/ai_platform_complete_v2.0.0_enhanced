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
  const upcoming = (daily ?? []).slice(0, days);
  if (!upcoming.length) return null;
  let total = 0;
  for (const day of upcoming) {
    const rain = farmerWeatherFromDay(day)?.rainMm ?? null;
    if (rain == null) return null;
    total += rain;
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
    const current = finite((d.ndvi as { current?: unknown }).current);
    if (current != null) return current;
  }
  return finite(d.mean_ndvi);
}

/** Provenance for the same observation whose NDVI is displayed; absent fields stay absent. */
export interface NdviProvenance {
  source: string | null;
  acquiredAt: string | null;
  qualityScore: number | null;
  validPixelPct: number | null;
}

export function ndviProvenanceFromCurrentResponse(data: unknown): NdviProvenance | null {
  if (ndviFromCurrentResponse(data) == null) return null;
  const d = data as Record<string, unknown>;
  if (d.available !== true) return null;
  const nonempty = (value: unknown) => typeof value === 'string' && value.trim() ? value.trim() : null;
  const pct = finite(d.valid_pixel_pct);
  return {
    source: nonempty(d.data_source),
    acquiredAt: nonempty(d.acquisition_date),
    qualityScore: finite(d.quality_score),
    validPixelPct: pct != null && pct >= 0 && pct <= 100 ? pct : null,
  };
}
