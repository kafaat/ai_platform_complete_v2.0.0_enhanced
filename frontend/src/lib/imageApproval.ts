// raster-service still sends an image it refuses to approve (cloud not accounted for, too few valid
// pixels, a replaced version), for diagnostic display only. Nothing is computed from it here either:
// no change against another date, no latest value, no zones.

// A drone's accepted image is evidence of its own day: it is shown, and no line or change is drawn
// between it and a satellite's image (ADR-0061).

type Flagged = { quality_gate_passed?: boolean | null };

export const DIAGNOSTIC_ONLY_AR = 'للعرض التشخيصيّ فقط: جودة الصورة لا تكفي لاعتماد القياس';

/** Shown in place of the day's newest image, which the image store could not give. */
export const OLDER_VERSION_AR = 'من نسخة أقدم لصورة اليوم نفسه: تعذّرت قراءة النسخة الأحدث، فلا يُعتمد القياس';

/** Only an explicit refusal counts: a source without the flag (vegetation-service) is not refused. */
export function isApproved(image: Flagged | null | undefined): boolean {
  return image?.quality_gate_passed !== false;
}

export const DRONE_IMAGE_AR = 'صورة درون: لا تُقارَن بصور القمر';

/** An approved image that may stand in one series with the satellite's images of other days. */
export function inSatelliteSeries(
  image: (Flagged & { drone_image?: boolean | null }) | null | undefined,
): boolean {
  return isApproved(image) && !image?.drone_image;
}

/** Change of each approved satellite date against the one before it. */
export function changesBetweenApproved(
  points: { date: string; value?: number | null; diagnosticOnly?: boolean; drone?: boolean }[],
): Map<string, number> {
  const changes = new Map<string, number>();
  const approved = points.filter((p) => p.date && !p.diagnosticOnly && !p.drone);
  for (let i = 1; i < approved.length; i++) {
    const { date, value } = approved[i];
    const before = approved[i - 1].value;
    if (typeof value === 'number' && Number.isFinite(value)
      && typeof before === 'number' && Number.isFinite(before)) {
      changes.set(date, value - before);
    }
  }
  return changes;
}

/** The grid as it came, without the zones that were drawn from a refused image. */
export function withoutRefusedZones<
  Z, G extends { zones: Z[]; indicator_product?: Flagged | null },
>(grid: G): G {
  return isApproved(grid.indicator_product) ? grid : { ...grid, zones: [] };
}
